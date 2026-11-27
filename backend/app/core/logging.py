from __future__ import annotations

import json
import logging
import re
import sys
from datetime import UTC, datetime
from typing import Any

from app.core.config import Settings
from app.core.request_context import get_request_id


class RequestContextFilter(logging.Filter):
    def __init__(self, service: str, environment: str) -> None:
        super().__init__()
        self.service = service
        self.environment = environment

    def filter(self, record: logging.LogRecord) -> bool:
        record.service = self.service
        record.environment = self.environment
        record.request_id = getattr(record, "request_id", None) or get_request_id()
        return True


# Query parameters that carry secrets: invitation tokens (/invitations/verify), the
# Gmail push secret (/webhooks/gmail?token=) and OAuth authorization codes (the
# /mailboxes/connect/*/callback redirects). I-65.
_SECRET_QUERY_PARAM = re.compile(r"([?&](?:token|code)=)[^&#\s\"]*", re.IGNORECASE)


def redact_secret_query_params(value: str) -> str:
    return _SECRET_QUERY_PARAM.sub(r"\1[REDACTED]", value)


class SecretQueryParamFilter(logging.Filter):
    """Redacts secret query parameters from uvicorn's access log, which logs the
    full request path including the query string."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(
                redact_secret_query_params(a) if isinstance(a, str) else a
                for a in record.args
            )
        if isinstance(record.msg, str):
            record.msg = redact_secret_query_params(record.msg)
        return True


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "service": getattr(record, "service", None),
            "environment": getattr(record, "environment", None),
            "request_id": getattr(record, "request_id", None),
            "message": record.getMessage(),
        }
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str, separators=(",", ":"))


def configure_logging(settings: Settings, *, service_name: str | None = None) -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.addFilter(
        RequestContextFilter(service_name or settings.service_name, settings.app_env)
    )
    if settings.log_format == "json":
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(
            logging.Formatter(
                "%(asctime)s %(levelname)s %(service)s %(environment)s "
                "%(request_id)s %(message)s"
            )
        )

    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(settings.log_level)

    # On the logger itself, so it applies whichever handler uvicorn configured.
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, SecretQueryParamFilter) for f in access.filters):
        access.addFilter(SecretQueryParamFilter())
