"""Open an API request's transaction in one round trip (I-108).

BEGIN, SET LOCAL ROLE, the user and workspace context, the profile row and the
membership lookup used to be seven round trips (~130 ms each) before a request's
first query. The dependencies in app/api/deps.py now only note what the transaction
needs; the statements go out as one message when the session first takes a
connection. That hook runs before any other statement can, so nothing ever executes
with the login role or without its context.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import psycopg
from psycopg.pq import ConnStatus, ExecStatus, TransactionStatus
from sqlalchemy import Connection, event
from sqlalchemy.orm import Session

from app.core.timing import record_round_trip

_KEY = "api_transaction"


class ConnectionLost(psycopg.OperationalError):
    """The pooled connection was dead: nothing of the request has run yet."""


@dataclass
class ApiTransaction:
    """What the request's (first) transaction starts with."""

    user_id: UUID | None = None
    workspace_id: UUID | None = None
    role_code: str | None = None  # the answer, once started
    started: bool = False


def expect_api_transaction(session: Session) -> None:
    session.info[_KEY] = ApiTransaction()


def pending_api_transaction(session: Any) -> ApiTransaction | None:
    """None once it has started, and for a session a test supplies itself."""
    info = getattr(session, "info", None)
    pending = info.get(_KEY) if isinstance(info, dict) else None
    return pending if pending is not None and not pending.started else None


def start_api_transaction(session: Session) -> None:
    """Take the connection now. A pooled connection that turns out to be dead is
    replaced once: no statement of the request has run, so repeating is safe."""
    try:
        session.connection()
    except ConnectionLost:
        session.rollback()
        session.connection()


def _statements(pending: ApiTransaction) -> list[str]:
    # A UUID's text form is hexadecimal and dashes, so it cannot break out of quotes.
    out = ["BEGIN", "SET LOCAL ROLE app_api"]
    if pending.user_id is not None:
        user = str(UUID(str(pending.user_id)))
        out.append(f"SELECT set_config('app.user_id', '{user}', true)")
        # Lazily ensures the caller's own profile row (profiles_api_insert policy).
        out.append(
            f"INSERT INTO profiles (id) VALUES ('{user}') ON CONFLICT (id) DO NOTHING"
        )
    if pending.workspace_id is not None:
        workspace = str(UUID(str(pending.workspace_id)))
        out.append(f"SELECT set_config('app.workspace_id', '{workspace}', true)")
        out.append("SELECT public.app_current_workspace_role()")
    return out


@event.listens_for(Session, "after_begin")
def _after_begin(session: Session, transaction: Any, connection: Connection) -> None:
    pending = pending_api_transaction(session)
    if pending is None:
        return
    pgconn = connection.connection.driver_connection.pgconn  # type: ignore[union-attr]
    if pgconn.transaction_status != TransactionStatus.IDLE:
        raise RuntimeError("The pooled connection is already inside a transaction")
    statements = _statements(pending)
    started = time.perf_counter()
    # psycopg itself would send BEGIN on its own first; it sees the open transaction
    # and commits or rolls it back as usual.
    result = pgconn.exec_(";".join(statements).encode())
    record_round_trip(queries=len(statements), seconds=time.perf_counter() - started)
    if pgconn.status == ConnStatus.BAD:
        connection.invalidate()
        raise ConnectionLost("The pooled database connection was closed")
    if result.status not in (ExecStatus.TUPLES_OK, ExecStatus.COMMAND_OK):
        raise psycopg.errors.error_from_result(result)
    if pending.workspace_id is not None:
        value = result.get_value(0, 0)
        pending.role_code = value.decode() if value is not None else None
    pending.started = True
