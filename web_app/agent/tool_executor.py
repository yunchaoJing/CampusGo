from concurrent.futures import ThreadPoolExecutor
from threading import BoundedSemaphore

from pydantic import ValidationError

from ..schemas.common import Success
from ..services.base import ServiceError
from ..services.provider_logging import amap_secrets, protect_http_logs
from .tool_errors import (
    MockEvidence,
    ReferenceNotFound,
    ToolResult,
    failure,
    provider_unavailable,
    service_failure,
)
from .tool_registry import ToolRegistry, build_tool_registry
from .tool_schemas import ToolContext


def _run_service(service_method, query, secrets):
    with protect_http_logs(secrets):
        return service_method(query)


def _redact(value, secrets):
    if isinstance(value, str):
        for secret in secrets:
            value = value.replace(secret, "[REDACTED]")
        return value
    if isinstance(value, dict):
        return {key: _redact(item, secrets) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact(item, secrets) for item in value]
    return value


def _success(name, source, data):
    return {"tool_name": name, "status": "success", "data": data, "error": None, "source": source}


class ToolExecutor:
    """Synchronous calls with a bounded pool and a per-call caller deadline."""

    def __init__(self, registry: ToolRegistry | None = None, *, timeout_s: float = 30, max_workers: int = 4):
        if not 0 < timeout_s <= 120:
            raise ValueError("工具超时必须在 0 到 120 秒之间")
        self.registry = registry if registry is not None else build_tool_registry()
        self.timeout_s = timeout_s
        self._pool = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="campusgo-tool")
        self._slots = BoundedSemaphore(max_workers)

    def close(self, *, wait=True) -> None:
        self._pool.shutdown(wait=wait, cancel_futures=True)

    def execute(self, name: str, arguments: dict, *, context: ToolContext | None = None) -> ToolResult:
        secrets = amap_secrets()
        definition = self.registry.get(name) if isinstance(name, str) else None
        if definition is None:
            label = _redact(name[:256], secrets)[:128] if isinstance(name, str) else ""
            return failure(label, "UNKNOWN_TOOL", "未知工具")
        try:
            service = definition.service()
            capability = service.capability
            if capability == "mock":
                return failure(name, "MOCK_NOT_ALLOWED", "演示工具不能用于真实查询", unavailable=True)
            if capability != "ready":
                return provider_unavailable(name, definition.module)
            query = definition.args_model.model_validate(arguments).to_query(context or ToolContext())
        except ValidationError:
            return failure(name, "INVALID_ARGUMENT", "参数无效")
        except ReferenceNotFound:
            return failure(name, "REFERENCE_NOT_FOUND", "所选地点或证据已失效，请重新确认")
        except MockEvidence:
            return failure(name, "MOCK_NOT_ALLOWED", "演示证据不能用于真实查询")
        except Exception:
            return failure(name, "UPSTREAM_ERROR", "查询服务暂时不可用")

        if not self._slots.acquire(blocking=False):
            return failure(name, "EXECUTOR_BUSY", "查询繁忙，请稍后重试")
        try:
            future = self._pool.submit(_run_service, getattr(service, definition.method), query, secrets)
        except Exception:
            self._slots.release()
            return failure(name, "EXECUTOR_UNAVAILABLE", "查询暂时无法执行")
        future.add_done_callback(lambda _: self._slots.release())
        try:
            result = future.result(timeout=self.timeout_s)
            if not isinstance(result, Success) or result.meta.module != definition.module:
                return failure(name, "INVALID_PROVIDER_RESPONSE", "服务返回的数据格式无效")
            if result.meta.source != "real":
                return failure(name, "MOCK_NOT_ALLOWED", "演示结果不能作为真实查询返回", unavailable=True)
            data = definition.result_model.model_validate(result.data).model_dump(
                mode="json", include=definition.output_fields,
            )
            return _success(name, definition.source, _redact(data, secrets) if secrets else data)
        except TimeoutError:
            future.cancel()
            return failure(name, "UPSTREAM_TIMEOUT", "查询超时，请稍后重试")
        except ValidationError:
            return failure(name, "INVALID_PROVIDER_RESPONSE", "服务返回的数据格式无效")
        except ServiceError as exc:
            if definition.module == "location" and exc.status == 404 and exc.error.code == "NO_RESULTS":
                return _success(name, definition.source, {
                    "exact_match": [], "fuzzy_match": [], "requires_confirmation": False,
                })
            return service_failure(name, definition.module, exc)
        except Exception:
            return failure(name, "UPSTREAM_ERROR", "查询服务暂时不可用")
