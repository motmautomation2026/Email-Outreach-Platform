"""On a REAL PostgreSQL, through the API as app_api: the inbox sync status (0060),
workspace usage, and mailbox settings that keep what a request leaves out."""

# ruff: noqa: E402, E501
from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest

pytest.importorskip("pgserver")
psycopg = pytest.importorskip("psycopg")

from fastapi.testclient import TestClient

from app.api.deps import get_verified_principal
from app.core.auth import AuthenticatedPrincipal
from app.core.config import reset_settings_cache
from app.main import create_app
from tests.support.real_pg import MIGRATOR, as_user, throwaway_database
from tests.support.real_seed import _insert, seed_world

SYNCED = datetime(2026, 12, 26, 9, 0, tzinfo=UTC)


@pytest.fixture(scope="module")
def uri():
    with throwaway_database(supabase_like=True) as value:
        yield value


@pytest.fixture(scope="module")
def worlds(uri):
    with psycopg.connect(uri, autocommit=True) as conn:
        mine, other = seed_world(conn), seed_world(conn)
        conn.execute("SET session_replication_role = replica")
        for world, failures in ((mine, 2), (other, 7)):
            _insert(conn, "mailbox_connections", workspace_id=world.ws, mailbox_id=world.mailbox_id, generation=1,
                    auth_mechanism="SMTP_PASSWORD", credential_ciphertext=b"x", nonce=b"0" * 12, encryption_key_id="v1")
            conn.execute("UPDATE public.mailboxes SET connection_state = 'CONNECTED', connected_generation = 1, provider_account_id = id::text WHERE id = %s", [world.mailbox_id])
            _insert(conn, "mailbox_sync_states", workspace_id=world.ws, mailbox_id=world.mailbox_id,
                    connection_generation=1, sync_scope="INBOX", cursor_data="secret-cursor",
                    status="LAGGING", last_complete_at=SYNCED, failure_count=failures)
        return mine, other


@pytest.fixture()
def client(uri, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", as_user(uri, MIGRATOR))
    reset_settings_cache()
    app = create_app()

    def as_member(user: uuid.UUID) -> TestClient:
        app.dependency_overrides[get_verified_principal] = lambda: AuthenticatedPrincipal(user_id=user, email=None)
        return TestClient(app, raise_server_exceptions=False)

    return as_member


def test_the_inbox_shows_the_sync_status_of_its_own_mailboxes(client, worlds) -> None:
    mine, other = worlds
    response = client(mine.member).get(f"/api/v1/workspaces/{mine.ws}/inbox/sync-status")
    assert response.status_code == 200, response.text
    body = response.json()
    items = body if isinstance(body, list) else next(v for v in body.values() if isinstance(v, list))
    [item] = [i for i in items if i["mailbox_id"] == str(mine.mailbox_id)]
    assert (item["failure_count"], item["last_complete_at"][:19]) == (2, "2026-12-26T09:00:00")
    assert str(other.mailbox_id) not in response.text
    assert client(mine.member).get(f"/api/v1/workspaces/{other.ws}/inbox/sync-status").status_code == 404


def test_app_api_reads_only_the_shown_columns_of_its_workspace(uri, worlds) -> None:
    mine, _ = worlds

    def as_api(sql: str, user: uuid.UUID = mine.member):
        with psycopg.connect(as_user(uri, MIGRATOR)) as conn:
            conn.execute("SET LOCAL ROLE app_api")
            conn.execute("SELECT set_config('app.user_id', %s, true), set_config('app.workspace_id', %s, true)",
                         [str(user), str(mine.ws)])
            return conn.execute(sql).fetchall()

    # No WHERE: row-level security alone hides the other workspace's row.
    assert as_api("SELECT mailbox_id, failure_count FROM public.mailbox_sync_states") == [(mine.mailbox_id, 2)]
    assert as_api("SELECT mailbox_id FROM public.mailbox_sync_states", uuid.uuid4()) == []
    for column in ("cursor_data", "lease_owner", "next_due_at", "connection_generation", "*"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            as_api(f"SELECT {column} FROM public.mailbox_sync_states")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        as_api("UPDATE public.mailbox_sync_states SET failure_count = 0 RETURNING 1")


def test_usage_counts_the_connected_mailboxes(client, worlds) -> None:
    mine, _ = worlds
    response = client(mine.member).get(f"/api/v1/workspaces/{mine.ws}/usage")
    assert response.status_code == 200, response.text
    assert response.json()["dimensions"]["active_mailboxes"]["used"] == 1


def test_a_mailbox_setting_left_out_of_the_request_is_kept(client, worlds) -> None:
    mine, _ = worlds
    path = f"/api/v1/workspaces/{mine.ws}/mailboxes/{mine.mailbox_id}"
    api = client(mine.owner)

    def patch(payload: dict[str, object]) -> tuple[object, object]:
        response = api.patch(path, json=payload)
        assert response.status_code == 200, response.text
        body = response.json()
        return body["sender_display_name"], body["signature_html"]

    assert patch({"sender_display_name": "Alex", "signature_html": "<p>A</p>"}) == ("Alex", "<p>A</p>")
    assert patch({}) == ("Alex", "<p>A</p>")
    assert patch({"sender_display_name": "Sam"}) == ("Sam", "<p>A</p>")
    assert patch({"signature_html": None}) == ("Sam", None)
