import logging
import os
from contextlib import contextmanager
from contextvars import ContextVar
from urllib.parse import quote, quote_plus


_http_secrets = ContextVar("provider_http_secrets", default=())


class _SecretLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        secrets = _http_secrets.get()
        if not secrets:
            return True
        message = logging.Formatter().format(record)
        return not any(secret in message for secret in secrets)


_secret_log_filter = _SecretLogFilter()


def amap_secrets(key: str | None = None) -> tuple[str, ...]:
    key = ((os.getenv("AMAP_KEY") or "") if key is None else key).strip()
    return tuple(dict.fromkeys((key, quote(key, safe=""), quote_plus(key)))) if key else ()


@contextmanager
def protect_http_logs(secrets: tuple[str, ...]):
    for name in ("urllib3.connectionpool", "urllib3.util.retry"):
        logging.getLogger(name).addFilter(_secret_log_filter)
    token = _http_secrets.set(secrets)
    try:
        yield
    finally:
        _http_secrets.reset(token)
