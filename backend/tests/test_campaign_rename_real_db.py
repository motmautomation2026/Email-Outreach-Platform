"""Rename a campaign in any status against a REAL PostgreSQL (I-119).

Runs as the real `app_api` role, so the grants, the campaigns_api_update policy and
the snapshot guard are exercised: renaming needs no migration.
"""

# ruff: noqa: E402, E501
from __future__ import annotations

from datetime import timedelta

import pytest

pytest.importorskip("pgserver")
psycopg = pytest.importorskip("psycopg")

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.api.deps import WorkspaceContext, get_db, get_workspace_context
from app.main import app
from tests.support.pause_support import (
    add_message,
    api,
    audit_count,
    draft_world,
    force_status,
    today_at,
    world,
)
from tests.support.real_pg import throwaway_database
from tests.support.real_seed import World

pytestmark = pytest.mark.filterwarnings("ignore")


@pytest.fixture(scope="module")
def uri():
    with throwaway_database() as value:
        yield value


@pytest.fixture(scope="module")
def session_factory(uri):
    engine = create_engine("postgresql+psycopg://" + uri.split("://", 1)[1], future=True)
    yield sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)
    engine.dispose()


@pytest.fixture()
def su(uri):
    conn = psycopg.connect(uri, autocommit=True)
    yield conn
    conn.close()


@pytest.fixture()
def rename(session_factory):
    """POST the rename through the real route as `role` of `w`."""
    acting: dict[str, object] = {}

    def override_get_db():
        session, _ = api(session_factory, acting["w"], acting["role"])  # type: ignore[arg-type]
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def override_ctx():
        w: World = acting["w"]  # type: ignore[assignment]
        user = {"MANAGER": w.manager, "MEMBER": w.member}.get(acting["role"], w.owner)
        return WorkspaceContext(workspace_id=w.ws, user_id=user, role_code=acting["role"])

    def call(w: World, name: str, version: int, *, role: str = "MANAGER", campaign_id=None):
        acting.update(w=w, role=role)
        return TestClient(app).post(
            f"/api/v1/workspaces/{w.ws}/campaigns/{campaign_id or w.campaign_id}/rename",
            json={"name": name, "expected_version": version},
        )

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_workspace_context] = override_ctx
    yield call
    app.dependency_overrides.clear()


def everything(su, w: World) -> dict:
    """Every row a rename must leave alone, and the campaign row itself."""
    return {
        table: su.execute(
            f"SELECT to_jsonb(t) FROM public.{table} t WHERE t.workspace_id=%s ORDER BY to_jsonb(t)::text", [w.ws]
        ).fetchall()
        for table in (
            "campaigns", "campaign_sequences", "sequence_steps", "campaign_settings_versions", "campaign_audiences",
            "campaign_audience_members", "campaign_mailboxes", "campaign_enrollments", "messages",
        )
    }


@pytest.mark.parametrize("status", ["DRAFT", "SCHEDULED", "RUNNING", "PAUSED", "ERROR", "COMPLETED", "ARCHIVED"])
def test_rename_changes_only_the_name_in_every_status(su, rename, status) -> None:
    w = draft_world(su) if status == "DRAFT" else world(su)
    if status != "DRAFT":
        add_message(su, w, 0, due_at=today_at(10) + timedelta(days=1))
        if status == "ERROR":
            su.execute("UPDATE public.campaigns SET status='ERROR', error_reason='x' WHERE id=%s", [w.campaign_id])
        elif status != "RUNNING":
            force_status(su, w, status)
    before = everything(su, w)
    old = before["campaigns"][0][0]

    response = rename(w, "  New name  ", old["version"])

    assert response.status_code == 200, response.text
    assert response.json()["name"] == "New name" and response.json()["status"] == status
    after = everything(su, w)
    new = after["campaigns"][0][0]
    assert {k for k in new if new[k] != old[k]} == {"name", "version", "updated_at"}
    assert response.json()["version"] == new["version"]
    assert {**after, "campaigns": None} == {**before, "campaigns": None}
    assert su.execute(
        "SELECT actor_id, before_state->>'name', after_state->>'name' FROM public.audit_events "
        "WHERE target_id=%s AND action='campaign.rename'",
        [w.campaign_id],
    ).fetchall() == [(w.manager, old["name"], "New name")]


def test_same_name_twice_is_a_noop_and_duplicates_are_allowed(su, rename) -> None:
    w = world(su)
    version = everything(su, w)["campaigns"][0][0]["version"]
    first = rename(w, "Same", version)
    again = rename(w, "Same", version)  # a retry of the same request
    assert first.status_code == again.status_code == 200
    assert again.json()["version"] == first.json()["version"]
    assert audit_count(su, w, "campaign.rename") == 1

    copy = su.execute(
        "INSERT INTO public.campaigns (workspace_id, name, creator_id) VALUES (%s,'Other',%s) RETURNING id, version",
        [w.ws, w.owner],
    ).fetchone()
    assert rename(w, "Same", copy[1], campaign_id=copy[0]).status_code == 200


def test_a_stale_version_says_someone_else_changed_it(su, rename) -> None:
    w = world(su)
    old = everything(su, w)["campaigns"][0][0]
    assert rename(w, "First", old["version"]).status_code == 200
    response = rename(w, "Second", old["version"])
    assert response.status_code == 409
    assert response.json()["error"]["message"] == (
        "This campaign was changed by someone else — refresh and try again"
    )
    assert everything(su, w)["campaigns"][0][0]["name"] == "First"


@pytest.mark.parametrize(("name", "ok"), [("", False), ("   ", False), ("x" * 201, False), (" " + "x" * 200 + " ", True)])
def test_the_name_is_trimmed_then_must_be_1_to_200_characters(su, rename, name, ok) -> None:
    w = world(su)
    response = rename(w, name, everything(su, w)["campaigns"][0][0]["version"])
    assert response.status_code == (200 if ok else 422)
    assert audit_count(su, w, "campaign.rename") == (1 if ok else 0)


def test_same_permission_as_editing(su, rename) -> None:
    draft, running = draft_world(su), world(su)
    version = everything(su, draft)["campaigns"][0][0]["version"]
    assert rename(draft, "No", version, role="VIEWER").status_code == 403
    assert rename(draft, "Yes", version, role="MEMBER").status_code == 200
    version = everything(su, running)["campaigns"][0][0]["version"]
    assert rename(running, "No", version, role="MEMBER").status_code == 403
    assert audit_count(su, running, "campaign.rename") == 0


def test_another_workspace_cannot_rename_it(su, rename) -> None:
    mine, theirs = world(su), world(su)
    before = everything(su, theirs)
    version = before["campaigns"][0][0]["version"]
    assert rename(mine, "Stolen", version, campaign_id=theirs.campaign_id).status_code == 404
    assert everything(su, theirs) == before
