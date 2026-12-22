from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool

from app.core.config import Settings
from app.db.connect_failures import on_engine_error

_created_engines: list[Engine] = []


@lru_cache
def get_engine(
    database_url: str,
    pool_size: int,
    max_overflow: int,
    pool_timeout: int,
    connect_timeout: int = 10,
) -> Engine:
    kwargs: dict[str, object] = {"pool_pre_ping": True}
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
                    # A connection older than 5 minutes is replaced at its next
                    # checkout, so a stale pooler connection does not live on.
                    # Idle connections (up to pool_size) still hold their slots.
                    "pool_recycle": 300,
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


def dispose_engine(settings: Settings) -> None:
    engine_from_settings(settings).dispose()


def reset_engine_cache() -> None:
    for engine in _created_engines:
        engine.dispose()
    _created_engines.clear()
    get_engine.cache_clear()
