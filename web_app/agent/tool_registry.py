from dataclasses import dataclass

from pydantic import BaseModel

from ..schemas.common import Module
from ..schemas.location import LocationResult
from ..schemas.nearby import NearbyResult
from ..schemas.recommendation import RecommendationResult
from ..schemas.route import RouteResult
from ..schemas.weather import WeatherResult
from ..services import registry as services
from .tool_schemas import (
    AssessRiskArgs,
    GetWeatherArgs,
    RoutePlanningArgs,
    SearchLocationArgs,
    SearchPlacesArgs,
    ToolArguments,
)

_LOCATION_FIELDS = {
    "name", "address", "type", "latitude", "longitude", "coordinate_system",
    "wgs84_latitude", "wgs84_longitude", "province", "city", "district",
}
_LOCATION_RESULT = {
    "exact_match": {"__all__": _LOCATION_FIELDS},
    "fuzzy_match": {"__all__": _LOCATION_FIELDS},
    "requires_confirmation": True,
}
_BASIC_STATS = {"min", "max", "average", "min_time", "max_time", "unit"}
_WEATHER_RESULT = {
    "latitude": True, "longitude": True, "coordinate_system": True, "date": True, "timezone": True,
    "weather": {"__all__": {
        "time", "temperature", "humidity", "precipitation", "precipitation_probability", "wind_speed",
    }},
    "summary": {
        "record_count": True, "period": {"start", "end"},
        "temperature": _BASIC_STATS, "humidity": _BASIC_STATS, "wind_speed": _BASIC_STATS,
        "precipitation_probability": {"max", "average", "max_time", "unit"},
        "precipitation": {"total", "max_hourly", "max_hourly_time", "unit"},
        "data_quality": {"complete", "expected_record_count", "actual_record_count",
                         "missing_hours", "duplicate_hours", "chronological"},
    },
}


@dataclass(frozen=True)
class ToolDefinition:
    name: str
    description: str
    module: Module
    method: str
    args_model: type[ToolArguments]
    result_model: type[BaseModel]
    source: str
    output_fields: dict | None = None

    def service(self):
        return getattr(services, self.module)

    def describe(self) -> dict:
        native = self.service().capability
        return {
            "name": self.name, "description": self.description, "module": self.module,
            "available": native == "ready",
            "availability": native if native in {"ready", "mock"} else "unavailable",
            "native_status": native, "parameters": self.args_model.model_json_schema(),
        }


class ToolRegistry:
    def __init__(self):
        self._tools: dict[str, ToolDefinition] = {}

    def register(self, definition: ToolDefinition) -> None:
        if definition.name in self._tools:
            raise ValueError("工具名称已注册")
        self._tools[definition.name] = definition

    def get(self, name: str) -> ToolDefinition | None:
        return self._tools.get(name)

    def list_tools(self, *, available_only=False) -> list[dict]:
        entries = [definition.describe() for definition in self._tools.values()]
        return [entry for entry in entries if entry["available"]] if available_only else entries

    def is_available(self, name: str) -> bool:
        definition = self.get(name)
        return definition is not None and definition.service().capability == "ready"

    def argument_schema(self, name: str) -> dict | None:
        definition = self.get(name)
        return definition.args_model.model_json_schema() if definition else None


def build_tool_registry() -> ToolRegistry:
    registry = ToolRegistry()
    for definition in (
        ToolDefinition(
            "search_location", "根据关键词和城市查找待确认的地点候选。", "location", "search_location",
            SearchLocationArgs, LocationResult, "amap", _LOCATION_RESULT,
        ),
        ToolDefinition(
            "get_weather", "查看已确认地点在明确日期与时段的预报。", "weather", "get_weather",
            GetWeatherArgs, WeatherResult, "open_meteo", _WEATHER_RESULT,
        ),
        ToolDefinition(
            "search_places", "按关键词或分类搜索已确认地点周边的 POI。", "nearby", "search_places",
            SearchPlacesArgs, NearbyResult, "amap",
        ),
        ToolDefinition(
            "route_planning", "查询两个已确认地点之间的步行或公交路线。", "route", "get_route",
            RoutePlanningArgs, RouteResult, "amap",
        ),
        ToolDefinition(
            "assess_risk", "根据可信天气或路线证据评估活动风险。", "recommendation", "recommend_outing",
            AssessRiskArgs, RecommendationResult, "recommendation_service",
        ),
    ):
        registry.register(definition)
    return registry
