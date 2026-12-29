"""I-108: the main pages' endpoints on a REAL PostgreSQL. Each may use only a few
round trips however many rows it shows (production's database is ~130 ms away), and
must answer exactly what the same reads answer when sent one after the other."""

# ruff: noqa: E402, E501
from __future__ import annotations

from urllib.parse import urlsplit

import pytest

pytest.importorskip("pgserver")
psycopg = pytest.importorskip("psycopg")

from fastapi.testclient import TestClient

from app.api.deps import get_verified_principal
from app.core.auth import AuthenticatedPrincipal
from app.core.config import reset_settings_cache
from app.db import read_together as read_together_module
from app.main import create_app
from tests.support.latency import DelayProxy, seed_pages
from tests.support.real_pg import MIGRATOR, as_user, throwaway_database

# The preamble and COMMIT are two of these; the rest are waves of queries.
MAX_ROUND_TRIPS = {
    "/campaigns": 4,
    "/campaigns/{campaign}": 3,
    "/campaigns/{campaign}/planning": 4,
    "/campaigns/{campaign}/sequence": 4,
    "/campaigns/{campaign}/mailboxes": 3,
    "/campaigns/{campaign}/settings": 4,
    "/campaigns/{campaign}/audience": 5,
    "/campaigns/{campaign}/leads-sheet": 4,
    "/campaigns/{campaign}/sheet-sync": 4,
    "/campaigns/{campaign}/preflight": 6,
    "/campaigns/{campaign}/review": 6,
    "/analytics/campaigns/{campaign}/activity": 3,
    "/analytics/campaigns/{campaign}/activity?start_date=2026-01-01&end_date=2026-12-31": 4,
    "/analytics/campaigns/{campaign}": 3,
    "/analytics/campaigns/{campaign}?period=30d": 4,
    "/analytics/dashboard?period=30d": 4,
    "/inbox/conversations": 4,
    "/inbox/conversations?tab=ALL&filter=UNREAD&q=good": 4,
    "/inbox/conversations/{conversation}": 3,
    "/leads": 3,
    "/lead-lists": 3,
    "/mailboxes": 4,
    "/mailboxes/{mailbox}": 5,
    "/mailboxes/{mailbox}/limits": 3,
    "/mailboxes/{mailbox}/safety-holds": 3,
}


@pytest.fixture(scope="module")
def database():
    with throwaway_database(supabase_like=True) as uri:
        with psycopg.connect(uri, autocommit=True) as conn:
            world = seed_pages(conn)
            conversation = conn.execute("SELECT id FROM public.conversations LIMIT 1").fetchone()[0]
        parts = urlsplit(as_user(uri, MIGRATOR))
        if parts.port is None:
            pytest.skip("this server only listens on a unix socket")
        proxy = DelayProxy(("127.0.0.1", parts.port), 0)
        url = parts._replace(netloc=f"{MIGRATOR}@127.0.0.1:{proxy.port}").geturl()
        yield world, conversation, proxy, url
        proxy.close()


@pytest.fixture()
def get(database, monkeypatch):
    world, conversation, proxy, url = database
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("DB_POOL_SIZE", "1")
    monkeypatch.setenv("DB_MAX_OVERFLOW", "0")
    reset_settings_cache()
    app = create_app()
    app.dependency_overrides[get_verified_principal] = lambda: AuthenticatedPrincipal(user_id=world.owner, email=None)
    ids = {"campaign": world.campaign_id, "mailbox": world.mailbox_id, "conversation": conversation}
    client = TestClient(app, raise_server_exceptions=False)

    def get(path: str):
        before = proxy.round_trips
        response = client.get(f"/api/v1/workspaces/{world.ws}{path.format(**ids)}")
        return response, proxy.round_trips - before

    get("/lead-lists")  # connects
    return get


@pytest.mark.parametrize("path", MAX_ROUND_TRIPS)
def test_a_page_needs_few_round_trips_and_answers_the_same(get, monkeypatch, path) -> None:
    together, trips = get(path)
    assert together.status_code == 200, together.text
    assert trips <= MAX_ROUND_TRIPS[path]
    monkeypatch.setattr(read_together_module, "_uses_psycopg", lambda _session: False)
    one_by_one, _ = get(path)
    assert together.json() == one_by_one.json()
