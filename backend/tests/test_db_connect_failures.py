"""I-90: a refused or failed database connect is logged as one clear line and
counted where /ready can see it, from every process. Nothing real is contacted:
the connect goes to a closed local port and Redis is fakeredis."""

# ruff: noqa: E501
from __future__ import annotations

import logging

import fakeredis
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from app.core.metrics import MetricsRegistry
from app.db import connect_failures
from app.db.connect_failures import (
    classify,
    recent_connect_failures,
    record_connect_failure,
)
from app.db.session import get_engine, reset_engine_cache
from app.main import create_app


@pytest.fixture
def fake_redis(monkeypatch):
    server = fakeredis.FakeServer()
    monkeypatch.setattr(
        connect_failures,
        "redis_client",
        lambda settings: fakeredis.FakeRedis(server=server, decode_responses=True),
    )
    MetricsRegistry.reset()
    yield
    reset_engine_cache()


@pytest.mark.parametrize(
    ("message", "reason"),
    [
        ("(EMAXCONNSESSION) max clients reached in session mode", "pooler_max_clients"),
        ("FATAL: Max client connections reached", "pooler_max_clients"),
        ("FATAL: sorry, too many clients already", "pooler_max_clients"),
        ("connection timeout expired", "connect_timeout"),
        ("connection refused\n\tIs the server running", "connection_refused"),
        ("could not translate host name", "connect_failed"),
    ],
)
def test_classify(message: str, reason: str) -> None:
    assert classify(Exception(message)) == reason


def test_a_failed_connect_is_logged_counted_and_visible_to_ready(fake_redis, caplog) -> None:
    engine = get_engine("postgresql+psycopg://u:p@127.0.0.1:1/postgres", 0, 0, 15, 1)
    caplog.set_level(logging.ERROR, logger="app.db.connect_failures")

    with pytest.raises(OperationalError), engine.connect() as conn:
        conn.execute(text("select 1"))

    line = next(r.getMessage() for r in caplog.records if "DB_CONNECT_FAILED" in r.getMessage())
    assert "reason=" in line and "sqlstate=" in line
    assert MetricsRegistry.get().get_count("db_connect_failures_total") == 1
    assert sum(recent_connect_failures(None).values()) == 1


def test_a_failed_query_is_not_counted_as_a_connect_failure(fake_redis) -> None:
    engine = get_engine("sqlite+pysqlite:///:memory:", 0, 0, 15)
    with pytest.raises(OperationalError), engine.connect() as conn:
        conn.execute(text("select * from no_such_table"))
    assert MetricsRegistry.get().get_count("db_connect_failures_total") == 0


def test_recording_never_raises_when_redis_is_down(monkeypatch) -> None:
    def down(settings):
        raise ConnectionError("redis down")

    monkeypatch.setattr(connect_failures, "redis_client", down)
    assert record_connect_failure(Exception("max clients reached")) == "pooler_max_clients"


def test_ready_reports_recent_connect_failures(monkeypatch) -> None:
    monkeypatch.setattr("app.api.v1.health.check_database", lambda s: {"ok": True})
    monkeypatch.setattr("app.api.v1.health.check_redis", lambda s: {"ok": True})
    monkeypatch.setattr(
        "app.api.v1.health.recent_connect_failures", lambda s: {"pooler_max_clients": 4}
    )
    body = TestClient(create_app()).get("/api/v1/ready").json()
    # Informational: past refusals (often in workers) do not fail API readiness.
    assert body["status"] == "ready"
    assert body["database_connect_failures_15m"] == {"pooler_max_clients": 4}
