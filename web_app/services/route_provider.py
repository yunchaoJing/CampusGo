import os

from pydantic import ValidationError

from route_planner import RouteError, plan_route
from weather_mcp import wgs84_to_gcj02

from ..schemas.common import Coordinates
from ..schemas.route import RouteOption, RouteQuery, RouteResult, RouteStep, TransitStep
from .base import ServiceError

_ERROR_STATUS = {
    "MISSING_API_KEY": (503, "MISSING_AMAP_KEY", "路线服务尚未配置高德 Web 服务 Key"),
    "UNSUPPORTED_MODE": (501, "UNSUPPORTED_TRANSPORT_MODE", "目前路线服务仅支持步行和公交"),
    "INVALID_COORDINATE": (422, "INVALID_COORDINATES", "路线坐标无效"),
    "MISSING_CITY": (422, "INVALID_INPUT", "公交查询需要起点城市"),
    "INVALID_CITY": (422, "INVALID_INPUT", "公交城市无效"),
    "NO_ROUTE": (404, "NO_ROUTE", "没有查到可用路线"),
    "RATE_LIMITED": (429, "RATE_LIMITED", "高德路线查询已达调用限制"),
    "HTTP_TIMEOUT": (504, "AMAP_TIMEOUT", "高德路线查询超时"),
    "JSON_PARSE_ERROR": (502, "INVALID_PROVIDER_RESPONSE", "高德路线响应无法解析"),
    "INVALID_PROVIDER_RESPONSE": (502, "INVALID_PROVIDER_RESPONSE", "高德路线响应缺少有效数据"),
}


def _amap_coordinates(point: Coordinates) -> tuple[float, float]:
    longitude, latitude = point.longitude, point.latitude
    if point.coordinate_system == "WGS84":
        longitude, latitude = wgs84_to_gcj02(longitude, latitude)
    return latitude, longitude


def _extend_geometry(geometry: list[Coordinates], polyline: str) -> None:
    if not isinstance(polyline, str) or not polyline.strip():
        raise ValueError("Missing route polyline")
    for position in polyline.split(";"):
        longitude, latitude = map(float, position.split(","))
        point = Coordinates(longitude=longitude, latitude=latitude, coordinate_system="GCJ-02")
        if not geometry or geometry[-1] != point:
            geometry.append(point)


def _transit_steps(segments):
    for segment in segments:
        if segment["unsupported_parts"] or (not segment["walking"] and not segment["buslines"]):
            raise ValueError("Incomplete transit segment")
        walking = segment["walking"]
        if walking and (walking["distance_m"] != 0 or walking["duration_s"] != 0 or walking["steps"]):
            # Amap gives geometry for the detailed walking steps of a transfer.
            yield walking["instruction"] or "步行换乘", walking, [part["polyline"] for part in walking["steps"]], None
        if segment["buslines"]:
            line = segment["buslines"][0]
            details = {
                field: value.strip()
                for field, value in {
                    "line_type": line.get("type"),
                    "departure_stop": line.get("departure_stop"),
                    "arrival_stop": line.get("arrival_stop"),
                }.items() if isinstance(value, str) and value.strip()
            }
            yield line["name"], line, [line["polyline"]], TransitStep(**details) if details else None


def _route_option(result: dict, mode: str) -> RouteOption:
    geometry: list[Coordinates] = []
    steps: list[RouteStep] = []
    sections = (
        ((step["instruction"], step, [step["polyline"]], None) for step in result["steps"])
        if mode == "walking" else _transit_steps(result["segments"])
    )
    for instruction, section, polylines, transit in sections:
        if not polylines:
            raise ValueError("Missing route geometry for step")
        steps.append(RouteStep(instruction=instruction, distance_m=section["distance_m"],
                               duration_s=section["duration_s"], transit=transit))
        for polyline in polylines:
            _extend_geometry(geometry, polyline)
    return RouteOption(distance_m=result["distance_m"], duration_s=result["duration_s"], steps=steps,
                       geometry=geometry, coordinate_system="GCJ-02", cost_cny=result.get("cost_cny"))


class AmapRouteProvider:
    @property
    def configured(self) -> bool:
        return bool((os.getenv("AMAP_KEY") or "").strip())

    def __call__(self, query: RouteQuery, /) -> RouteResult:
        try:
            origin = _amap_coordinates(query.origin)
            destination = _amap_coordinates(query.destination)
            result = plan_route(
                *origin, *destination, mode=query.mode, city=query.city,
                validate_transit=lambda candidate: _route_option(candidate, "transit"),
            )
            return RouteResult(mode=query.mode, routes=[_route_option(result, query.mode)])
        except RouteError as exc:
            status, code, message = _ERROR_STATUS.get(exc.code, (502, "UPSTREAM_ERROR", "高德路线服务暂不可用"))
            # The planner already limits details to a numeric infocode or retry interval.
            raise ServiceError(status, code, message, exc.detail) from None
        except (ValidationError, AttributeError, KeyError, TypeError, ValueError, OverflowError):
            raise ServiceError(502, "INVALID_PROVIDER_RESPONSE", "高德路线响应缺少有效步骤、轨迹或指标") from None
