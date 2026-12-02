"""PATCH /api/v1/me: the signed-in user edits their own display name.

SQLite stands in for the database here (validation + "only the caller's row" by the
route's own WHERE). RLS/column grants on real PostgreSQL are covered by
tests/test_me_profile_real_db.py."""

from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.deps import get_current_user, get_db
from app.core.auth import AuthenticatedPrincipal
from app.main import create_app

ME = uuid.uuid4()
OTHER = uuid.uuid4()


@pytest.fixture
def setup():
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    session = sessionmaker(bind=engine)()
    session.execute(
        text("CREATE TABLE profiles (id TEXT PRIMARY KEY, display_name TEXT)")
    )
    session.execute(
        text("INSERT INTO profiles VALUES (:me, 'Old Name'), (:other, 'Other Person')"),
        {"me": str(ME), "other": str(OTHER)},
    )
    session.commit()

    app = create_app()
    app.dependency_overrides[get_db] = lambda: session
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedPrincipal(
        user_id=ME, email="me@example.com"
    )
    yield TestClient(app), session
    session.close()


def names(session):
    rows = session.execute(text("SELECT id, display_name FROM profiles")).all()
    return {row[0]: row[1] for row in rows}


def test_updates_trimmed_display_name_of_caller_only(setup):
    client, session = setup
    response = client.patch("/api/v1/me", json={"display_name": "  Ada Lovelace  "})
    assert response.status_code == 200, response.text
    assert response.json() == {
        "id": str(ME),
        "display_name": "Ada Lovelace",
        "email": "me@example.com",
    }
    assert names(session) == {str(ME): "Ada Lovelace", str(OTHER): "Other Person"}


def test_accepts_exactly_100_characters(setup):
    client, _ = setup
    response = client.patch("/api/v1/me", json={"display_name": "x" * 100})
    assert response.status_code == 200
    assert response.json()["display_name"] == "x" * 100


@pytest.mark.parametrize(
    "body",
    [
        {"display_name": ""},
        {"display_name": "    "},
        {"display_name": "x" * 101},
        {"display_name": None},
        {"display_name": 42},
        {},
        # A client may not name whose profile to change.
        {"display_name": "Mallory", "id": str(OTHER)},
    ],
)
def test_rejects_invalid_payloads(setup, body):
    client, session = setup
    response = client.patch("/api/v1/me", json=body)
    assert response.status_code == 422, response.text
    assert names(session) == {str(ME): "Old Name", str(OTHER): "Other Person"}


def test_requires_authentication():
    app = create_app()
    response = TestClient(app).patch("/api/v1/me", json={"display_name": "Ada"})
    assert response.status_code == 401
