"""CampusGo 路线规划：高德 Web 服务 API 封装。
可独立 import 和测试，不含任何 MCP 代码。
距离单位：米(m)；耗时单位：秒(s)。
"""
from __future__ import annotations

import math
import os
from collections.abc import Callable
from typing import Any, Dict, Optional

import requests

from web_app.services.provider_logging import amap_secrets, protect_http_logs

AMAP_BASE = "https://restapi.amap.com"
WALKING_PATH = "/v3/direction/walking"
TRANSIT_PATH = "/v3/direction/transit/integrated"

SUPPORTED_MODES = ("walking", "transit")
DEFAULT_TIMEOUT = 10

# 路径规划"无路线"类 infocode（官方：20800~20803）。这是正常业务结果，不是上游故障。
NO_ROUTE_INFOCODES = {"20800", "20801", "20802", "20803"}
RATE_LIMIT_INFOCODES = {"10003", "10004", "10010", "10014", "10015", "10019", "10020", "10021", "10029",
                       "10044", "10045", "40000", "40003"}


class RouteError(Exception):
    """可预期错误。带稳定 code，便于上层 switch，不依赖文案。"""
    def __init__(self, code: str, message: str, detail: Any = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail

    def to_dict(self) -> Dict[str, Any]:
        result = {"success": False, "error_code": self.code, "error": self.message}
        if self.detail is not None:
            result["details"] = self.detail
        return result


def _get_api_key() -> str:
    key = os.environ.get("AMAP_KEY")
    if not key or not key.strip():
        raise RouteError(
            "MISSING_API_KEY",
            "环境变量 AMAP_KEY 未设置。请先执行 export AMAP_KEY=你的Web服务Key",
        )
    return key.strip()


def _fmt_coord(value: Any, name: str) -> str:
    """校验并格式化单个坐标，返回保留6位小数的字符串。"""
    if isinstance(value, bool):
        raise RouteError("INVALID_COORDINATE", f"{name}不是合法数字")
    try:
        v = float(value)
    except (TypeError, ValueError, OverflowError):
        raise RouteError("INVALID_COORDINATE", f"{name}不是合法数字") from None
    if v != v or v in (float("inf"), float("-inf")):   # NaN / Inf
        raise RouteError("INVALID_COORDINATE", f"{name}不是有限数：{value!r}")
    if "纬度" in name and not -90 <= v <= 90:
        raise RouteError("INVALID_COORDINATE", f"{name}越界(应-90~90)：{v}")
    if "经度" in name and not -180 <= v <= 180:
        raise RouteError("INVALID_COORDINATE", f"{name}越界(应-180~180)：{v}")
    return f"{v:.6f}"


def _build_location(lat: float, lon: float, kind: str) -> str:
    """拼成高德要求的 '经度,纬度'（经度在前）。"""
    lon_s = _fmt_coord(lon, f"{kind}经度")
    lat_s = _fmt_coord(lat, f"{kind}纬度")
    return f"{lon_s},{lat_s}"


def _to_int(value: Any) -> Optional[int]:
    """高德数值字段是字符串且可能缺失/为空。取不到就返回 None，绝不猜。"""
    if value is None:
        return None
    try:
        number = int(str(value).strip())
        return number if number >= 0 else None
    except (TypeError, ValueError):
        return None


def _fare(value: Any) -> Optional[float]:
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def _http_get_json(path: str, params: Dict[str, str], timeout: int) -> Dict[str, Any]:
    try:
        with protect_http_logs(amap_secrets(params["key"])):
            resp = requests.get(f"{AMAP_BASE}{path}", params=params, timeout=timeout, allow_redirects=False)
    except requests.Timeout:
        raise RouteError("HTTP_TIMEOUT", f"请求高德接口超时（{timeout}s）") from None
    except requests.ConnectionError:
        raise RouteError("HTTP_CONNECTION_ERROR", "无法连接高德接口，请检查网络/DNS") from None
    except requests.RequestException:
        raise RouteError("HTTP_ERROR", "请求高德接口失败") from None

    if resp.status_code == 429:
        retry = resp.headers.get("Retry-After", "")
        details = {"retry_after_seconds": int(retry)} if retry.isascii() and retry.isdecimal() and len(retry) <= 9 else None
        raise RouteError("RATE_LIMITED", "高德路径规划已达调用限制", details)
    if resp.status_code != 200:
        raise RouteError(
            "HTTP_STATUS_ERROR",
            f"高德接口返回HTTP {resp.status_code}",
        )
    try:
        data = resp.json()
    except ValueError:
        raise RouteError(
            "JSON_PARSE_ERROR",
            "高德返回内容不是合法JSON（可能被代理/网关拦截或返回了HTML）",
        ) from None
    if not isinstance(data, dict) or str(data.get("status")) not in {"0", "1"}:
        raise RouteError("INVALID_PROVIDER_RESPONSE", "高德返回的路径规划响应格式异常")
    return data


def _check_business_status(data: Dict[str, Any]) -> None:
    """高德业务失败也在HTTP 200内，靠status/infocode判断。"""
    status = str(data.get("status", "0"))
    if status == "1":
        return
    infocode = str(data.get("infocode", ""))
    details = {"infocode": infocode} if len(infocode) == 5 and infocode.isascii() and infocode.isdecimal() else None
    if infocode in RATE_LIMIT_INFOCODES:
        raise RouteError("RATE_LIMITED", "高德路径规划已达调用限制", details)
    if infocode in NO_ROUTE_INFOCODES:
        raise RouteError("NO_ROUTE", "未规划出可用路线", details)
    raise RouteError("AMAP_API_ERROR", "高德路径规划返回业务错误", details)


def _walk_steps(path: Dict[str, Any]) -> list:
    steps = []
    for raw in path.get("steps") or []:
        steps.append({
            "instruction": raw.get("instruction"),          # 如"向南步行16米左转"
            "distance_m": _to_int(raw.get("distance")),
            "duration_s": _to_int(raw.get("duration")),
            "road": raw.get("road") or None,
            "action": raw.get("action") or None,            # 主动作：左转/右转/直行...
            "polyline": raw.get("polyline"),
        })
    return steps


def _transit_segments(transit: Dict[str, Any]) -> list:
    """把公交方案segments压成可读摘要。字段缺失一律None，不臆造。"""
    out = []
    for seg in transit.get("segments") or []:
        walking = seg.get("walking") or {}
        bus = seg.get("bus") or {}
        buslines = []
        for bl in bus.get("buslines") or []:
            buslines.append({
                "name": bl.get("name"),                     # 如 445路(..--..)
                "type": bl.get("type"),                     # 公交/地铁线路
                "departure_stop": (bl.get("departure_stop") or {}).get("name"),
                "arrival_stop": (bl.get("arrival_stop") or {}).get("name"),
                "distance_m": _to_int(bl.get("distance")),
                "duration_s": _to_int(bl.get("duration")),
                "polyline": bl.get("polyline"),
            })
        out.append({
            "walking": {
                "instruction": seg.get("instruction"),
                "distance_m": _to_int(walking.get("distance")),
                "duration_s": _to_int(walking.get("duration")),
                "steps": _walk_steps(walking),
            } if walking else None,
            "buslines": buslines,
            "unsupported_parts": [part for part in ("railway", "taxi") if seg.get(part)],
        })
    return out


def _transit_distance(segments: list) -> Optional[int]:
    """Sum actual walking and selected bus distances, never straight-line estimates."""
    distances = []
    for segment in segments:
        if segment["unsupported_parts"]:
            return None
        if segment["walking"] is not None:
            distances.append(segment["walking"]["distance_m"])
        if segment["buslines"]:
            distances.append(segment["buslines"][0]["distance_m"])
    return sum(distances) if distances and all(distance is not None for distance in distances) else None


def _first_transit_result(transits, origin, destination, validate_transit):
    for transit in transits:
        try:
            segments = _transit_segments(transit)
            if not segments or any(
                segment["unsupported_parts"] or not (segment["walking"] or segment["buslines"])
                for segment in segments
            ):
                continue
            result = {
                "success": True,
                "mode": "transit",
                "origin": origin,
                "destination": destination,
                "distance_m": _transit_distance(segments),
                "duration_s": _to_int(transit.get("duration")),
                "cost_cny": _fare(transit.get("cost")),
                "walking_distance_m": _to_int(transit.get("walking_distance")),
                "segments": segments,
                "step_count": len(segments),
                "raw_route_count": len(transits),
                "unit": {"distance": "meter", "duration": "second", "cost": "CNY"},
                "provider": "amap",
                "api_path": TRANSIT_PATH,
            }
            if validate_transit is not None:
                validate_transit(result)
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
            continue
        return result
    raise RouteError("INVALID_PROVIDER_RESPONSE", "高德返回的公交候选均含不支持的路段或缺少有效数据")


def plan_route(
    origin_latitude: float,
    origin_longitude: float,
    destination_latitude: float,
    destination_longitude: float,
    mode: str = "walking",
    city: Optional[str] = None,
    cityd: Optional[str] = None,
    timeout: int = DEFAULT_TIMEOUT,
    *,
    validate_transit: Callable[[dict], object] | None = None,
) -> Dict[str, Any]:
    """查询步行或公共交通路线。

    返回统一字典：success / mode / origin / destination / distance_m / duration_s
    / steps(步行) 或 segments(公交) / 错误字段。距离单位米，耗时单位秒。
    调用方可通过 validate_transit 验证公交候选的附加契约，校验失败时抛出 ValueError。
    """
    if mode not in SUPPORTED_MODES:
        raise RouteError(
            "UNSUPPORTED_MODE",
            f"当前仅支持：{', '.join(SUPPORTED_MODES)}",
        )
    if mode == "transit" and (not isinstance(city, str) or not city.strip()):
        raise RouteError("MISSING_CITY", "公交路径规划需要起点城市")
    if cityd is not None and (not isinstance(cityd, str) or not cityd.strip()):
        raise RouteError("INVALID_CITY", "终点城市必须是非空字符串")
    if type(timeout) is not int or timeout <= 0:
        raise RouteError("INVALID_TIMEOUT", "超时必须是正整数秒")

    origin = _build_location(origin_latitude, origin_longitude, "起点")
    destination = _build_location(destination_latitude, destination_longitude, "终点")
    key = _get_api_key()
    base_params = {"key": key, "origin": origin, "destination": destination}

    # ---------- 步行 ----------
    if mode == "walking":
        data = _http_get_json(WALKING_PATH, base_params, timeout)
        _check_business_status(data)
        paths = (data.get("route") or {}).get("paths") or []
        if not paths:
            raise RouteError("NO_ROUTE", "步行接口status=1但未返回paths")
        best = paths[0]
        steps = _walk_steps(best)
        return {
            "success": True,
            "mode": "walking",
            "origin": origin,           # "经度,纬度"
            "destination": destination,
            "distance_m": _to_int(best.get("distance")),
            "duration_s": _to_int(best.get("duration")),
            "steps": steps,
            "step_count": len(steps),
            "raw_route_count": len(paths),
            "unit": {"distance": "meter", "duration": "second"},
            "provider": "amap",
            "api_path": WALKING_PATH,
        }

    # ---------- 公交 ----------
    params = dict(base_params)
    if city:
        params["city"] = city.strip()   # 高德公交必填，城市名或citycode
    params["extensions"] = "all"
    if cityd:
        params["cityd"] = cityd.strip() # 跨城公交必填
    data = _http_get_json(TRANSIT_PATH, params, timeout)
    _check_business_status(data)
    route = data.get("route")
    if route is not None and not isinstance(route, dict):
        raise RouteError("INVALID_PROVIDER_RESPONSE", "高德公交响应 route 字段格式异常")
    transits = (route or {}).get("transits")
    if transits is None or transits == []:
        raise RouteError("NO_ROUTE", "公交接口status=1但未返回transits（建议传city）")
    if not isinstance(transits, list):
        raise RouteError("INVALID_PROVIDER_RESPONSE", "高德公交候选列表格式异常")
    return _first_transit_result(transits, origin, destination, validate_transit)
