from typing import Literal, NotRequired, TypedDict

from ..services.base import ServiceError

ToolStatus = Literal["success", "error", "unavailable"]
REGISTRY_SOURCE = "agent_tool_registry"


class ToolFailure(TypedDict):
    code: str
    message: str
    retry_after_seconds: NotRequired[int]


class ToolResult(TypedDict):
    tool_name: str
    status: ToolStatus
    data: dict | None
    error: ToolFailure | None
    source: str


class ReferenceNotFound(Exception):
    """A tool argument did not resolve against trusted context."""


class MockEvidence(Exception):
    """The supplied evidence is not usable in a real tool invocation."""


def failure(name: str, code: str, message: str, *, unavailable=False) -> ToolResult:
    return {
        "tool_name": name, "status": "unavailable" if unavailable else "error",
        "data": None, "error": {"code": code, "message": message}, "source": REGISTRY_SOURCE,
    }


def service_failure(name: str, module: str, exc: ServiceError) -> ToolResult:
    code = exc.error.code
    details = exc.error.details or {}
    if exc.status == 429 or str(details.get("infocode")) == "10045":
        error = failure(name, "RATE_LIMITED", "查询次数受限，请稍后重试")
        retry = details.get("retry_after_seconds")
        if type(retry) is int and retry >= 0:
            error["error"]["retry_after_seconds"] = retry
        return error
    if exc.status == 504 or code in {"TIMEOUT", "AMAP_TIMEOUT"}:
        return failure(name, "UPSTREAM_TIMEOUT", "查询超时，请稍后重试")
    if code == "UNSUPPORTED_TRANSPORT_MODE":
        return failure(name, code, "路线服务目前仅支持步行和公交", unavailable=True)
    if code == "NO_ROUTE":
        return failure(name, code, "没有查到可用路线", unavailable=True)
    if code == "MISSING_AMAP_KEY" or exc.status == 501:
        return provider_unavailable(name, module)
    if exc.status == 422:
        return failure(name, "INVALID_ARGUMENT", "查询参数无效或超出服务支持范围")
    if code == "INCOMPLETE_WEATHER_DATA":
        return failure(name, code, "天气数据未覆盖请求时段")
    if code == "INVALID_PROVIDER_RESPONSE":
        return failure(name, code, "服务返回的数据格式无效")
    return failure(name, "UPSTREAM_ERROR", "查询服务暂时不可用")


def provider_unavailable(name: str, module: str) -> ToolResult:
    label = {"location": "地点服务", "nearby": "周边服务", "route": "路线服务",
             "recommendation": "风险评估服务", "weather": "天气服务"}.get(module, "查询服务")
    return failure(name, "PROVIDER_NOT_CONFIGURED", f"{label}尚未配置", unavailable=True)
