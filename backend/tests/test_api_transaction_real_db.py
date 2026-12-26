"""I-108: the request preamble in one round trip, and pooled connections without a
ping, on a REAL PostgreSQL behind a proxy that counts round trips."""

# ruff: noqa: E402, E501
from __future__ import annotations

import logging
import time
import uuid
from urllib.parse import urlsplit

import pytest

pytest.importorskip("pgserver")
psycopg = pytest.importorskip("psycopg")

from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import event, text
from sqlalchemy.orm import Session

from app.api import deps
from app.api.deps import (
    WorkspaceContext,
    get_db,
    get_verified_principal,
    get_workspace_context,
)
from app.core.auth import AuthenticatedPrincipal
from app.core.config import reset_settings_cache
from app.db import session as db_session
from app.db.health import check_database
from app.main import create_app
from tests.support.latency import DelayProxy
from tests.support.real_pg import MIGRATOR, as_user, throwaway_database
from tests.support.real_seed import seed_world


@pytest.fixture(scope="module")
def uri():
    with throwaway_database(supabase_like=True) as value:
        yield value


@pytest.fixture(scope="module")
def world(uri):
    with psycopg.connect(uri, autocommit=True) as conn:
        return seed_world(conn)


@pytest.fixture()
def proxy(uri):
    parts = urlsplit(uri)
    if parts.port is None:
        pytest.skip("this server only listens on a unix socket")
    value = DelayProxy(("127.0.0.1", parts.port), 0)
    yield value
    value.close()


@pytest.fixture()
def app(uri, proxy, monkeypatch) -> FastAPI:
    # As in production: the login role is not app_api and bypasses RLS, so a request
    # that skipped the preamble would see too much rather than fail.
    url = urlsplit(as_user(uri, MIGRATOR))._replace(netloc=f"{MIGRATOR}@127.0.0.1:{proxy.port}")
    monkeypatch.setenv("DATABASE_URL", url.geturl())
    monkeypatch.setenv("DB_POOL_SIZE", "1")
    monkeypatch.setenv("DB_MAX_OVERFLOW", "0")
    reset_settings_cache()
    app = create_app()

    @app.get("/who/{workspace_id}")
    def who(context: WorkspaceContext = Depends(get_workspace_context), db: Session = Depends(get_db)):
        row = db.execute(text(
            "SELECT current_user AS role, current_setting('app.user_id') AS uid,"
            " current_setting('app.workspace_id') AS ws, (SELECT count(*) FROM workspaces) AS visible"
        )).mappings().one()
        return {**row, "role_code": context.role_code}

    @app.get("/public")
    def public(db: Session = Depends(get_db)):
        return dict(db.execute(text(
            "SELECT current_user AS role, coalesce(current_setting('app.user_id', true), '') AS uid"
        )).mappings().one())

    return app


def client_for(app: FastAPI, user: uuid.UUID) -> TestClient:
    app.dependency_overrides[get_verified_principal] = lambda: AuthenticatedPrincipal(user_id=user, email=None)
    return TestClient(app, raise_server_exceptions=False)


def test_a_workspace_request_opens_its_transaction_in_one_round_trip(app, proxy, world) -> None:
    client = client_for(app, world.manager)
    assert client.get(f"/who/{world.ws}").status_code == 200  # connects
    before = proxy.round_trips
    body = client.get(f"/who/{world.ws}").json()
    assert body == {"role": "app_api", "uid": str(world.manager), "ws": str(world.ws), "visible": 1, "role_code": "MANAGER"}
    # Preamble, the endpoint's one query, COMMIT.
    assert proxy.round_trips - before == 3


def test_nothing_leaks_into_the_next_request_on_the_same_connection(app, proxy, world) -> None:
    client = client_for(app, world.manager)
    client.get(f"/who/{world.ws}")
    assert client.get("/public").json() == {"role": "app_api", "uid": ""}
    assert proxy.connections == 1


def test_a_workspace_of_someone_else_is_still_404(app, uri, world) -> None:
    with psycopg.connect(uri, autocommit=True) as conn:
        other = seed_world(conn)
    client = client_for(app, other.owner)
    assert client.get(f"/who/{world.ws}").status_code == 404
    assert client.get(f"/who/{uuid.uuid4()}").status_code == 404
    assert client.get(f"/who/{other.ws}").json()["visible"] == 1


def test_the_profile_row_is_still_created_on_first_use(app, uri, world) -> None:
    newcomer = uuid.uuid4()
    with psycopg.connect(uri, autocommit=True) as conn:
        conn.execute("INSERT INTO auth.users (id) VALUES (%s)", [newcomer])
        assert client_for(app, newcomer).get("/api/v1/me").status_code == 200
        assert conn.execute("SELECT count(*) FROM public.profiles WHERE id = %s", [newcomer]).fetchone() == (1,)


def kill_connections(uri: str) -> None:
    with psycopg.connect(uri, autocommit=True) as conn:
        conn.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = %s", [MIGRATOR]
        )


def wait_until_closed() -> None:
    time.sleep(0.3)  # the server's goodbye reaches the idle socket


def test_a_connection_closed_while_idle_is_replaced_without_a_ping(app, uri, proxy, world) -> None:
    client = client_for(app, world.manager)
    client.get(f"/who/{world.ws}")
    kill_connections(uri)
    wait_until_closed()
    assert client.get(f"/who/{world.ws}").status_code == 200
    assert proxy.connections == 2


def test_a_connection_that_dies_unnoticed_is_retried_once(app, uri, proxy, world) -> None:
    client = client_for(app, world.manager)
    client.get(f"/who/{world.ws}")
    engine = db_session.engine_from_settings(deps.Settings.current())
    event.remove(engine, "checkout", db_session._replace_closed_connection)
    kill_connections(uri)
    wait_until_closed()
    assert client.get(f"/who/{world.ws}").json()["role"] == "app_api"
    assert proxy.connections == 2


def test_the_database_check_of_ready_is_one_round_trip(app, proxy) -> None:
    settings = deps.Settings.current()
    assert check_database(settings) == {"ok": True}
    before = proxy.round_trips
    assert check_database(settings) == {"ok": True}
    assert proxy.round_trips - before == 1


def test_every_request_logs_its_timing_without_ids_or_query(app, world) -> None:
    lines: list[str] = []
    handler = logging.Handler()
    handler.emit = lambda record: lines.append(record.getMessage())  # type: ignore[method-assign]
    logger = logging.getLogger("app.core.timing")
    logger.addHandler(handler)
    try:
        client = client_for(app, world.manager)
        client.get(f"/who/{world.ws}?token=secret")
        response = client.get(f"/who/{world.ws}?token=secret")
    finally:
        logger.removeHandler(handler)
    line = lines[-1]
    assert "route=/who/{workspace_id}" in line and "status=200" in line
    assert "round_trips=2" in line and "queries=7" in line and "connects=0" in line
    assert "secret" not in line and str(world.ws) not in line
    assert "round trips" in response.headers["Server-Timing"]
