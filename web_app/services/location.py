import os

import weather_mcp

from ..schemas.common import Capability
from ..schemas.location import LocationQuery, LocationResult, SearchRequest
from .base import Service, ServiceError, unwrap_mcp
from .provider_logging import amap_secrets, protect_http_logs


LOCATION_ERROR_MESSAGES = {
    "EMPTY_KEYWORD": "地点关键词不能为空",
    "EMPTY_CITY": "城市名称不能为空",
    "MISSING_AMAP_KEY": "未配置高德地图 API Key",
    "AMAP_TIMEOUT": "地点搜索请求超时",
    "AMAP_NETWORK_ERROR": "地点搜索网络请求异常",
    "AMAP_RATE_LIMITED": "地点搜索次数受限，请稍后重试",
    "AMAP_HTTP_ERROR": "高德地图 HTTP 请求失败",
    "AMAP_INVALID_JSON": "高德地图返回的数据不是有效 JSON",
    "AMAP_INVALID_RESPONSE": "高德地图返回的数据格式异常",
    "AMAP_INVALID_POI_DATA": "高德 POI 数据格式异常",
    "AMAP_API_ERROR": "高德地图地点搜索失败",
    "PROVIDER_ERROR": "地点搜索服务暂时不可用",
}


def _public_failure(result: dict) -> dict:
    code = result.get("error_code")
    if not isinstance(code, str) or code not in LOCATION_ERROR_MESSAGES:
        code = "PROVIDER_ERROR"
    message = LOCATION_ERROR_MESSAGES[code]
    payload = {"success": False, "error": message, "error_code": code}
    infocode = result.get("infocode")
    if type(infocode) is int:
        infocode = str(infocode)
    if code == "AMAP_API_ERROR" and isinstance(infocode, str) and (
        len(infocode) == 5 and infocode.isascii() and infocode.isdecimal()
    ):
        payload["infocode"] = infocode
        if infocode == "10045":
            payload["error"] = LOCATION_ERROR_MESSAGES["AMAP_RATE_LIMITED"]

    retry = result.get("retry_after_seconds")
    if (code == "AMAP_RATE_LIMITED" or payload.get("infocode") == "10045") and (
        type(retry) is int and 1 <= retry <= 2**31 - 1
    ):
        payload["retry_after_seconds"] = retry
    return payload


class LocationService(Service[LocationQuery, LocationResult]):
    module = "location"
    result_model = LocationResult

    def __init__(self):
        super().__init__(self._search)

    @property
    def capability(self) -> Capability:
        if not (os.getenv("AMAP_KEY") or "").strip():
            return "unavailable"
        return super().capability

    def legacy(self, request: SearchRequest) -> dict:
        try:
            with protect_http_logs(amap_secrets()):
                result = weather_mcp.search_location(request.keyword.strip(), request.city.strip())
        except Exception:
            return _public_failure({"error_code": "PROVIDER_ERROR"})
        if not isinstance(result, dict):
            return _public_failure({"error_code": "AMAP_INVALID_RESPONSE"})
        return result if result.get("success") is True else _public_failure(result)

    def search_location(self, request: LocationQuery):
        return self.run(request)

    def _search(self, request: LocationQuery) -> dict:
        data = unwrap_mcp(self.legacy(request))
        if data.get("exact_match") == [] and data.get("fuzzy_match") == []:
            raise ServiceError(404, "NO_RESULTS", "没有找到匹配地点")
        return data
