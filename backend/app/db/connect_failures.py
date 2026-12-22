"""Failed database connects: one clear log line plus a cross-process count (I-90).

Every engine (API, Celery workers, scheduler, rate-controller) reports a failed
connection open here. The log line names the reason in a fixed, greppable form;
the count goes to a per-minute Redis hash so /api/v1/ready can show the last 15
minutes across all processes (in-process metrics are invisible outside a worker).
Recording is best effort: it never raises over the original error.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from sqlalchemy.engine import ExceptionContext

from app.core.config import Settings
from app.core.metrics import MetricsRegistry
from app.services.redis_health import redis_client

logger = logging.getLogger(__name__)

WINDOW_MINUTES = 15
_KEY = "outly:db_connect_failures:{minute}"
_KEY_TTL_SECONDS = 3600
_DETAIL_CHARS = 200


def classify(exc: BaseException) -> str:
    text = str(getattr(exc, "orig", None) or exc).lower()
    if any(
        marker in text
        for marker in (
            "emaxconn",
            "max client",
            "too many clients",
            "remaining connection slots",
        )
    ):
        return "pooler_max_clients"
    if "timeout" in text or "timed out" in text:
        return "connect_timeout"
    if "refused" in text:
        return "connection_refused"
    return "connect_failed"


def record_connect_failure(exc: BaseException, settings: Settings | None = None) -> str:
    reason = classify(exc)
    orig: Any = getattr(exc, "orig", None) or exc
    logger.error(
        "DB_CONNECT_FAILED reason=%s type=%s sqlstate=%s detail=%r",
        reason,
        type(orig).__name__,
        getattr(orig, "sqlstate", None),
        str(orig)[:_DETAIL_CHARS],
    )
    MetricsRegistry.get().increment("db_connect_failures_total", reason=reason)
    try:
        client = redis_client(settings or Settings.current())
        try:
            key = _KEY.format(minute=int(time.time() // 60))
            pipe = client.pipeline()
            pipe.hincrby(key, reason, 1)
            pipe.expire(key, _KEY_TTL_SECONDS)
            pipe.execute()
        finally:
            client.close()
    except Exception:  # the signal must never become a second failure
        logger.debug("Could not record the connect failure in Redis", exc_info=True)
    return reason


def recent_connect_failures(settings: Settings | None) -> dict[str, int]:
    """Failed connects per reason over the last WINDOW_MINUTES, all processes."""
    minute = int(time.time() // 60)
    client = redis_client(settings or Settings.current())
    try:
        pipe = client.pipeline()
        for m in range(minute - WINDOW_MINUTES + 1, minute + 1):
            pipe.hgetall(_KEY.format(minute=m))
        totals: dict[str, int] = {}
        for counts in pipe.execute():
            for reason, count in counts.items():
                totals[reason] = totals.get(reason, 0) + int(count)
        return totals
    finally:
        client.close()


def on_engine_error(context: ExceptionContext) -> None:
    """SQLAlchemy handle_error hook. No connection means opening one failed (a
    failed query on an open connection is not a connect failure)."""
    if context.connection is None:
        record_connect_failure(context.original_exception)
