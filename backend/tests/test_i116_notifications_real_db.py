"""I-116 (SCRUM-185/89/99): the notification endpoints the web app calls, as app_api on a
Supabase-like PostgreSQL. The JSON keys asserted here are the ones the pages read."""

# ruff: noqa: E402
from __future__ import annotations

import uuid
from contextlib import contextmanager

import pytest

pytest.importorskip("pgserver")
psycopg = pytest.importorskip("psycopg")

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.api.deps import get_verified_principal
from app.core.auth import AuthenticatedPrincipal
from app.main import app
from tests.support.real_pg import MIGRATOR, as_user, throwaway_database
from tests.support.real_seed import _insert, seed_world

pytestmark = pytest.mark.filterwarnings("ignore")
PREFS = "/api/v1/me/notifications/preferences"


@pytest.fixture(scope="module")
def uri():
    with throwaway_database(supabase_like=True) as value:
        yield value


@pytest.fixture(scope="module")
def session_factory(uri):
    login = as_user(uri, MIGRATOR)
    engine = create_engine("postgresql+psycopg://" + login.split("://", 1)[1])
    yield sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    engine.dispose()


@pytest.fixture()
def su(uri):
    conn = psycopg.connect(uri, autocommit=True)
    yield conn
    conn.close()


@pytest.fixture()
def client_as(session_factory, monkeypatch):
    @contextmanager
    def scope(_settings):
        session = session_factory()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    monkeypatch.setattr("app.api.deps.session_scope", scope)

    def make(user_id):
        app.dependency_overrides[get_verified_principal] = lambda: (
            AuthenticatedPrincipal(user_id=user_id, email=f"{user_id}@example.com")
        )
        return TestClient(app)

    yield make
    app.dependency_overrides.clear()


def test_preferences_default_save_and_stay_private(client_as, su):
    w = seed_world(su)
    first = client_as(w.owner).get(PREFS)
    assert first.status_code == 200, first.text
    assert first.json()["email_enabled"] is True
    assert first.json()["categories"]["deliverability"] is True

    body = {
        "email_enabled": False,
        "in_app_enabled": True,
        "categories": {**first.json()["categories"], "deliverability": False},
    }
    saved = client_as(w.owner).patch(PREFS, json=body)
    assert saved.status_code == 200, saved.text
    assert client_as(w.owner).get(PREFS).json() == body
    # Another member keeps the defaults.
    assert client_as(w.member).get(PREFS).json()["email_enabled"] is True


def test_notification_list_shape_and_marking_read(client_as, su):
    w = seed_world(su)
    su.execute("SET session_replication_role = replica")
    ids = [uuid.uuid4(), uuid.uuid4()]
    membership = su.execute(
        "SELECT id FROM public.workspace_memberships WHERE user_id = %s", [w.owner]
    ).fetchone()[0]
    for notification_id in ids:
        _insert(
            su,
            "notifications",
            id=notification_id,
            workspace_id=w.ws,
            recipient_user_id=w.owner,
            recipient_membership_id=membership,
            source_event_id=uuid.uuid4(),
            type="mailbox.reconnect_required",
            summary="Reconnect sender@acme.test",
            resource_link="/app/mailboxes",
        )
    su.execute("SET session_replication_role = origin")
    base = f"/api/v1/workspaces/{w.ws}/notifications"

    listing = client_as(w.owner).get(base).json()
    assert (listing["total"], listing["unread_count"]) == (2, 2)
    assert listing["items"][0]["summary"] == "Reconnect sender@acme.test"
    assert client_as(w.owner).get(f"{base}/unread-count").json() == {"unread_count": 2}
    assert client_as(w.member).get(base).json()["items"] == []

    assert client_as(w.owner).post(f"{base}/{ids[0]}/read").status_code == 204
    assert client_as(w.owner).get(f"{base}/unread-count").json() == {"unread_count": 1}
    assert client_as(w.owner).post(f"{base}/mark-all-read").json() == {"marked_read": 1}
