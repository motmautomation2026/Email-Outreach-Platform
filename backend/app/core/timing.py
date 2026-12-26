"""Per-request timing (I-108): total time, database time, queries and round trips.

The database is far from the API (Paris to Mumbai, ~130 ms), so the number of
sequential round trips, not query cost, decides how long a page takes. One
`REQUEST_TIMING` log line per request plus a `Server-Timing` response header
(shown by the browser's network panel). The commit runs after the response is
sent, so it is in neither.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from fastapi import Request, Response
from sqlalchemy import Engine, event

logger = logging.getLogger(__name__)


@dataclass
class DbStats:
    queries: int = 0
    round_trips: int = 0
    connects: int = 0
    seconds: float = 0.0


# The object is shared with the worker threads a sync endpoint runs in.
_stats: ContextVar[DbStats | None] = ContextVar("db_stats", default=None)


def record_round_trip(*, queries: int, seconds: float) -> None:
    """One trip to the database that carried `queries` statements."""
    if (stats := _stats.get()) is not None:
        stats.queries += queries
        stats.round_trips += 1
        stats.seconds += seconds


def count_extra_queries(count: int) -> None:
    """The other statements of a batch the engine reported as one query."""
    if (stats := _stats.get()) is not None:
        stats.queries += count


def instrument_engine(engine: Engine) -> None:
    @event.listens_for(engine, "before_cursor_execute")
    def _before(conn: Any, cursor: Any, sql: Any, params: Any, ctx: Any, many: Any):  # type: ignore[no-untyped-def]
        stats = _stats.get()
        if stats is None:
            return
        # psycopg sends BEGIN on its own just before a transaction's first statement.
        info = getattr(conn.connection.driver_connection, "info", None)
        if info is not None and info.transaction_status == 0:  # IDLE
            stats.round_trips += 1
        conn.info["timing_started"] = time.perf_counter()

    @event.listens_for(engine, "after_cursor_execute")
    def _after(conn: Any, cursor: Any, sql: Any, params: Any, ctx: Any, many: Any):  # type: ignore[no-untyped-def]
        started = conn.info.pop("timing_started", None)
        if started is not None:
            record_round_trip(queries=1, seconds=time.perf_counter() - started)

    @event.listens_for(engine, "connect")
    def _connect(dbapi_connection: Any, record: Any) -> None:
        if (stats := _stats.get()) is not None:
            stats.connects += 1


async def request_timing_middleware(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    stats = DbStats()
    token = _stats.set(stats)
    started = time.perf_counter()
    try:
        response = await call_next(request)
    finally:
        _stats.reset(token)
    total_ms = (time.perf_counter() - started) * 1000
    db_ms = stats.seconds * 1000
    # The path with its parameters named, never their values (tokens, ids), and
    # never the query string.
    route = "unmatched"
    if "route" in request.scope:
        route = request.scope["path"]  # decoded, like the values below
        for name, value in request.path_params.items():
            route = route.replace(str(value), f"{{{name}}}")
    logger.info(
        "REQUEST_TIMING method=%s route=%s status=%s total_ms=%.0f db_ms=%.0f "
        "queries=%d round_trips=%d connects=%d",
        request.method,
        route,
        response.status_code,
        total_ms,
        db_ms,
        stats.queries,
        stats.round_trips,
        stats.connects,
    )
    response.headers["Server-Timing"] = (
        f'total;dur={total_ms:.0f}, db;dur={db_ms:.0f};desc="{stats.queries} queries, '
        f'{stats.round_trips} round trips, {stats.connects} connects"'
    )
    return response
