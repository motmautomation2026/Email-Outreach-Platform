"""PATCH /api/v1/me on a Supabase-like PostgreSQL, as production runs it.

The real get_db/get_current_user run (login role MIGRATOR -> SET LOCAL ROLE app_api ->
app.user_id from the verified token); only token verification is stubbed. Proves the
existing 0001/0018 column grant + profiles_api_update RLS policy are enough (no
migration) and that one user can never write another user's profile row."""

# ruff: noqa: E402
from __future__ import annotations

import uuid
from contextlib import contextmanager

import pytest

pytest.importorskip("pgserver")
psycopg = pytest.importorskip("psycopg")

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.api.deps import get_verified_principal
from app.core.auth import AuthenticatedPrincipal
from app.db.context import set_transaction_context
from app.main import app
from tests.support.real_pg import MIGRATOR, as_user, throwaway_database
from tests.support.real_seed import _insert

pytestmark = pytest.mark.filterwarnings("ignore")


@pytest.fixture(scope="module")
def uri():
    with throwaway_database(supabase_like=True) as value:
        yield value


@pytest.fixture(scope="module")
def session_factory(uri):
    login = as_user(uri, MIGRATOR)
    engine = create_engine("postgresql+psycopg://" + login.split("://", 1)[1], future=True)
    yield sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)
    engine.dispose()


@pytest.fixture()
def su(uri):
    conn = psycopg.connect(uri, autocommit=True)
    yield conn
    conn.close()


def user(su, name):
    user_id = uuid.uuid4()
    su.execute("INSERT INTO auth.users (id, email) VALUES (%s, %s)", [user_id, f"{user_id}@example.com"])
    _insert(su, "profiles", id=user_id, display_name=name)
    return user_id


def name_of(su, user_id):
    return su.execute("SELECT display_name FROM public.profiles WHERE id = %s", [user_id]).fetchone()[0]


@pytest.fixture()
def client_as(session_factory, monkeypatch):
    @contextmanager
    def mimic_session_scope(_settings):
        session = session_factory()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    monkeypatch.setattr("app.api.deps.session_scope", mimic_session_scope)

    def make(user_id):
        app.dependency_overrides[get_verified_principal] = lambda: AuthenticatedPrincipal(
            user_id=user_id, email=f"{user_id}@example.com"
        )
        return TestClient(app)

    yield make
    app.dependency_overrides.clear()


def test_route_updates_own_display_name_as_app_api(client_as, su):
    me, other = user(su, "Old Name"), user(su, "Other Person")
    resp = client_as(me).patch("/api/v1/me", json={"display_name": "  New Name "})
    assert resp.status_code == 200, resp.text
    assert resp.json()["display_name"] == "New Name"
    assert name_of(su, me) == "New Name"
    assert name_of(su, other) == "Other Person"
    # GET /me reads the same row back.
    assert client_as(me).get("/api/v1/me").json()["display_name"] == "New Name"


def test_app_api_cannot_update_another_users_profile_row(session_factory, su):
    me, other = user(su, "Me"), user(su, "Victim")
    session = session_factory()
    try:
        session.execute(text("SET LOCAL ROLE app_api"))
        set_transaction_context(session, user_id=me)
        result = session.execute(
            text("UPDATE profiles SET display_name = 'Hacked' WHERE id = :id"),
            {"id": str(other)},
        )
        assert result.rowcount == 0  # RLS hides the row; nothing is written
        session.commit()
    finally:
        session.close()
    assert name_of(su, other) == "Victim"


def test_app_api_cannot_reassign_its_row_to_another_user(session_factory, su):
    me = user(su, "Me")
    session = session_factory()
    try:
        session.execute(text("SET LOCAL ROLE app_api"))
        set_transaction_context(session, user_id=me)
        with pytest.raises(Exception, match="permission denied"):
            session.execute(
                text("UPDATE profiles SET id = :new WHERE id = :id"),
                {"id": str(me), "new": str(uuid.uuid4())},
            )
    finally:
        session.rollback()
        session.close()
