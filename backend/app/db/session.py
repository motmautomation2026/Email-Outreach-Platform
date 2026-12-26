from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache
from typing import Any

import psycopg
from sqlalchemy import Engine, create_engine, event
from sqlalchemy.exc import DisconnectionError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool

from app.core.config import Settings
from app.core.timing import instrument_engine
from app.db.connect_failures import on_engine_error

logger = logging.getLogger(__name__)

_created_engines: list[Engine] = []


def _replace_closed_connection(
    dbapi_connection: Any, record: object, proxy: object
) -> None:
    """Instead of pool_pre_ping, which costs a round trip per checkout (I-108): read
    what has already arrived on the idle socket. A connection the pooler closed, or
    one the keepalives gave up on, fails here at no cost, and the pool opens a new
    one. Losing it later than this is a 503, which the web app retries for reads."""
    try:
        # The first call can stop at the server's goodbye message, before the close.
        dbapi_connection.pgconn.consume_input()
        dbapi_connection.pgconn.consume_input()
    except psycopg.OperationalError as exc:
        raise DisconnectionError("The idle connection was closed") from exc


@lru_cache
def get_engine(
    database_url: str,
    pool_size: int,
    max_overflow: int,
    pool_timeout: int,
    connect_timeout: int = 10,
) -> Engine:
    kwargs: dict[str, object] = {}
    if database_url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False}
    else:
        if pool_size == 0:
            # No idle connections: each use opens one and closes it on release.
            # For background processes that touch the database in short, infrequent
            # bursts, so they hold a Session-pooler client slot only while working
            # instead of for their whole lifetime (the pooler caps total clients).
            kwargs["poolclass"] = NullPool
        else:
            kwargs.update(
                {
                    "pool_size": pool_size,
                    "max_overflow": max_overflow,
                    "pool_timeout": pool_timeout,
                    # A connection older than 30 minutes is replaced at its next
                    # checkout. Opening one costs about a second (TCP, TLS and login
                    # against a database 130 ms away), so not more often.
                    # Idle connections (up to pool_size) still hold their slots.
                    "pool_recycle": 1800,
                }
            )
        kwargs["connect_args"] = {
            # A connect that stalls must fail (and be retried by the client)
            # rather than block a request indefinitely; keepalives let a
            # connection silently dropped by the pooler/NAT be noticed.
            "connect_timeout": connect_timeout,
            "keepalives": 1,
            "keepalives_idle": 30,
            "keepalives_interval": 10,
            "keepalives_count": 3,
        }
    engine = create_engine(database_url, **kwargs)
    # A refused/failed connect gets one clear log line and a count /ready shows.
    event.listen(engine, "handle_error", on_engine_error)
    instrument_engine(engine)
    if engine.dialect.driver == "psycopg":
        event.listen(engine, "checkout", _replace_closed_connection)
    _created_engines.append(engine)
    return engine


def engine_from_settings(settings: Settings) -> Engine:
    return get_engine(
        settings.database_url,
        settings.db_pool_size,
        settings.db_max_overflow,
        settings.db_pool_timeout_seconds,
        settings.db_connect_timeout_seconds,
    )


def make_session_factory(settings: Settings) -> sessionmaker[Session]:
    return sessionmaker(
        bind=engine_from_settings(settings),
        autoflush=False,
        expire_on_commit=False,
        future=True,
    )


def SessionLocal() -> Session:
    return make_session_factory(Settings.current())()


@contextmanager
def session_scope(settings: Settings) -> Iterator[Session]:
    session = make_session_factory(settings)()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def warm_pool(settings: Settings) -> None:
    """Open the pool's idle connections before the first visitor needs them. Best
    effort: a database that is down at boot is reported by /ready and by requests."""
    engine = engine_from_settings(settings)
    opened = []
    try:
        if engine.dialect.driver == "psycopg":
            for _ in range(settings.db_pool_size):
                opened.append(engine.connect())
    except Exception:
        logger.warning("Could not open the database pool at startup", exc_info=True)
    finally:
        for connection in opened:
            connection.close()


def dispose_engine(settings: Settings) -> None:
    engine_from_settings(settings).dispose()


def reset_engine_cache() -> None:
    for engine in _created_engines:
        engine.dispose()
    _created_engines.clear()
    get_engine.cache_clear()
