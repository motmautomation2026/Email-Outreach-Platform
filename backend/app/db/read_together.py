"""Run independent reads in one round trip (I-108).

The database is ~130 ms away, so a page that runs ten small queries one after the
other waits 1.3 s for the network alone. `read_together` calls read functions that
stay written as plain sequential code, but sends the queries they are waiting for
together: each function runs until its first query that has no answer yet, all those
queries go out as one message, and the functions are called again with the answers
in memory, until all of them return. Three functions of two queries each cost two
round trips instead of six.

The queries run in the caller's transaction, so role, RLS and workspace context are
exactly as before. Only for functions that read: they are called more than once, and
a statement that is not a SELECT is refused.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from typing import Any
from uuid import UUID

import psycopg
from sqlalchemy import Connection, Engine, Result, event, text
from sqlalchemy.engine.result import IteratorResult, SimpleResultMetaData
from sqlalchemy.orm import ORMExecuteState, Session

from app.core.timing import count_extra_queries

Statement = tuple[str, dict[str, Any]]
_Rows = tuple[list[str], list[tuple[Any, ...]]]
_STATE = "read_together"


def scope_statement(role: str, workspace_id: UUID) -> Statement:
    """SET LOCAL ROLE plus the workspace context, as one statement."""
    return (
        "SELECT set_config('role', :role, true), "
        "set_config('app.workspace_id', :ws, true)",
        {"role": role, "ws": str(workspace_id)},
    )


def _uses_psycopg(session: Any) -> bool:
    if not isinstance(session, Session):
        return False  # a test double
    bind = session.get_bind()
    return isinstance(bind, Engine | Connection) and bind.dialect.driver == "psycopg"


def run_batch(session: Session, statements: Sequence[Statement]) -> list[_Rows]:
    """(column names, rows) of each statement, in one round trip. psycopg's simple
    query protocol: one ordinary message, which any pooler passes through."""
    connection = session.connection()
    # Values are quoted by libpq for this connection, never formatted by hand.
    quoter = psycopg.ClientCursor(connection.connection.driver_connection)  # type: ignore[arg-type]
    rendered = []
    for sql, params in statements:
        # Without the source's indentation: a message over ~14 kB takes extra round
        # trips on a real network (TCP slow start).
        sql = re.sub(r"\n\s+", "\n", sql)
        compiled = text(sql).compile(dialect=connection.dialect)
        rendered.append(
            quoter.mogrify(str(compiled), compiled.construct_params(params))
        )
    result = connection.exec_driver_sql(
        ";\n".join(rendered), execution_options={"no_parameters": True}
    )
    cursor: Any = result.cursor
    out: list[_Rows] = []
    while True:
        out.append(([c.name for c in cursor.description], cursor.fetchall()))
        if not cursor.nextset():
            break
    result.close()
    count_extra_queries(len(statements) - 1)
    return out


class _Waiting(BaseException):
    """The read needs a query that has not been sent. Not an Exception, so that a
    read's own `except Exception` cannot swallow it."""


class _State:
    def __init__(self) -> None:
        self.answers: dict[str, _Rows] = {}
        self.wanted: dict[str, Statement] = {}

    def on_execute(self, execute: ORMExecuteState) -> Result[Any]:
        sql, params = str(execute.statement), dict(execute.parameters or {})  # type: ignore[arg-type]
        if not sql.lstrip().upper().startswith(("SELECT", "WITH")):
            raise RuntimeError("read_together only runs SELECT statements")
        key = repr((sql, sorted(params.items())))
        if key not in self.answers:
            self.wanted[key] = (sql, params)
            raise _Waiting
        columns, rows = self.answers[key]
        return IteratorResult(SimpleResultMetaData(columns), iter(rows))


def _attempt(reads: Sequence[Callable[[], Any]]) -> list[Any]:
    out: list[Any] = []
    waiting = False
    for read in reads:
        try:
            out.append(read())
        except _Waiting:
            waiting = True
        except Exception:
            # As in sequential code, the first read to fail decides. While an
            # earlier one is unfinished this one just runs, and fails, again.
            if not waiting:
                raise
    if waiting:
        raise _Waiting
    return out


def read_together(
    session: Session, *reads: Callable[[], Any], scope: Statement | None = None
) -> list[Any]:
    """The reads' return values, in order. `scope` (see `scope_statement`) is sent
    ahead of the first queries, in the same round trip. Calls can be nested."""
    if not _uses_psycopg(session):
        if scope is not None and _has_roles(session):
            session.execute(text(scope[0]), scope[1])
        return [read() for read in reads]
    if _STATE in session.info:
        if scope is not None:
            raise RuntimeError("a nested read_together cannot change the scope")
        return _attempt(reads)
    state = session.info[_STATE] = _State()
    prefix = [scope] if scope is not None else []
    event.listen(session, "do_orm_execute", state.on_execute)
    try:
        while True:
            state.wanted = {}
            try:
                return _attempt(reads)
            except _Waiting:
                batch = prefix + list(state.wanted.values())
                results = run_batch(session, batch)[len(prefix) :]
                state.answers.update(zip(state.wanted, results, strict=True))
                prefix = []
    finally:
        event.remove(session, "do_orm_execute", state.on_execute)
        del session.info[_STATE]


def _has_roles(session: Any) -> bool:
    """False on SQLite (unit tests), which has neither roles nor set_config()."""
    bind = session.get_bind()
    return bool(bind) and getattr(bind.dialect, "name", "") != "sqlite"
