"""Restore (unarchive) archived campaigns against a REAL PostgreSQL -- ADR-0023.

Runs as the real `app_api` / `app_scheduler` roles with migrations 0001-0052, so
the snapshot guard, the campaigns_api_update policy and the grants are exercised
for real. No email is sent and nothing touches the production-linked project.
"""

# ruff: noqa: E402, E501
from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

pytest.importorskip("pgserver")
psycopg = pytest.importorskip("psycopg")

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker

from app.api.deps import WorkspaceContext, get_db, get_workspace_context
from app.core.errors import AppError
from app.main import app
from app.modules.campaigns.service import CampaignService
from app.modules.scheduler.repository import SchedulerRepository
from tests.support.pause_support import (
    FakeProducer,
    add_message,
    api,
    audit_count,
    camp,
    discoverable,
    draft_world,
    force_status,
    reconcile,
    resume,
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
def producer(monkeypatch) -> FakeProducer:
    fake = FakeProducer()
    monkeypatch.setattr("app.services.task_dispatch.get_task_producer", lambda *a, **k: fake)
    monkeypatch.setattr("app.modules.campaigns.preflight.unsubscribe_ready", lambda s: True)
    return fake


def _call(session_factory, w: World, role: str, method: str, expected: int):
    session, ctx = api(session_factory, w, role)
    try:
        out = getattr(CampaignService(session), method)(ctx, w.campaign_id, expected)
        session.commit()
        return out
    finally:
        session.close()


def archive(session_factory, su, w: World, role: str = "MANAGER"):
    return _call(session_factory, w, role, "archive_campaign", camp(su, w)["version"])


def restore(session_factory, su, w: World, role: str = "MANAGER", *, expected: int | None = None):
    return _call(session_factory, w, role, "unarchive_campaign", expected or camp(su, w)["version"])


def row(su, w: World) -> dict:
    cur = su.execute(
        "SELECT status, previous_status, archived_at, paused_at, version, schedule_generation "
        "FROM public.campaigns WHERE id=%s",
        [w.campaign_id],
    )
    return dict(zip([d.name for d in cur.description], cur.fetchone(), strict=True))


def _claim(session_factory, w: World, message_id: uuid.UUID, at: datetime):
    session = session_factory()
    try:
        result = SchedulerRepository(session).claim_due_message(
            workspace_id=w.ws, message_id=message_id, authoritative_now=at
        )
        session.commit()
        return result
    finally:
        session.close()


# ---------------------------------------------------------------------------
# target state (R2) and audit (R4)
# ---------------------------------------------------------------------------


def test_member_archives_and_restores_a_draft_back_to_draft(session_factory, su, producer) -> None:
    w = draft_world(su)
    archive(session_factory, su, w, "MEMBER")
    assert row(su, w)["status"] == "ARCHIVED"

    out = restore(session_factory, su, w, "MEMBER")

    after = row(su, w)
    assert out.status == "DRAFT" and after["status"] == "DRAFT"
    assert after["archived_at"] is None and after["paused_at"] is None
    assert after["previous_status"] == "DRAFT"  # kept from the archive, never 'ARCHIVED'
    audit = su.execute(
        "SELECT actor_id, before_state->>'status', after_state->>'status' FROM public.audit_events "
        "WHERE target_id=%s AND action='campaign.unarchived'",
        [w.campaign_id],
    ).fetchall()
    assert audit == [(w.member, "ARCHIVED", "DRAFT")]


@pytest.mark.parametrize("before", ["PAUSED", "COMPLETED", "SCHEDULED", "ERROR"])
def test_an_activated_campaign_always_comes_back_paused(session_factory, su, producer, before) -> None:
    w = world(su, status="PAUSED")
    if before == "PAUSED":
        archive(session_factory, su, w)
    else:
        force_status(su, w, "ARCHIVED")
        su.execute("SET session_replication_role = replica")
        su.execute(
            "UPDATE public.campaigns SET previous_status=%s, error_reason='x' WHERE id=%s",
            [before, w.campaign_id],
        )
        su.execute("SET session_replication_role = origin")

    out = restore(session_factory, su, w)

    after = row(su, w)
    assert out.status == "PAUSED" and after["status"] == "PAUSED"
    assert after["paused_at"] is not None and after["archived_at"] is None
    assert after["schedule_generation"] == 1  # restore is not a resume: no fence bump
    assert audit_count(su, w, "campaign.unarchived") == 1
    assert not producer.sent  # no reconcile, nothing dispatched


def test_restoring_twice_is_an_idempotent_noop(session_factory, su, producer) -> None:
    w = world(su, status="PAUSED")
    archive(session_factory, su, w)
    first = restore(session_factory, su, w)

    again = restore(session_factory, su, w, expected=first.version - 1)  # stale second tab

    assert again.status == "PAUSED"
    assert row(su, w)["version"] == first.version
    assert audit_count(su, w, "campaign.unarchived") == 1


def test_restore_of_a_campaign_that_is_not_archived_is_a_state_conflict(session_factory, su, producer) -> None:
    w = world(su)  # RUNNING
    with pytest.raises(AppError) as info:
        restore(session_factory, su, w)
    assert info.value.status_code == 409 and info.value.code == "state_conflict"
    assert row(su, w)["status"] == "RUNNING"


# ---------------------------------------------------------------------------
# refusals (R1, R3)
# ---------------------------------------------------------------------------


def test_an_erased_campaign_is_not_restorable(session_factory, su, producer) -> None:
    w = world(su, status="PAUSED")
    archive(session_factory, su, w)
    su.execute("SET session_replication_role = replica")
    su.execute("UPDATE public.campaigns SET erased_at = now() WHERE id=%s", [w.campaign_id])
    su.execute("SET session_replication_role = origin")

    with pytest.raises(AppError) as info:
        restore(session_factory, su, w)

    assert info.value.status_code == 409 and info.value.code == "campaign_not_restorable"
    assert row(su, w)["status"] == "ARCHIVED"
    assert audit_count(su, w, "campaign.unarchived") == 0


def test_a_purged_campaign_is_not_found(session_factory, su, producer) -> None:
    w = draft_world(su)
    gone = World(**{**w.__dict__, "campaign_id": uuid.uuid4()})
    with pytest.raises(AppError) as info:
        restore(session_factory, su, gone, expected=1)
    assert info.value.status_code == 404


def test_restore_with_a_stale_version_conflicts(session_factory, su, producer) -> None:
    w = world(su, status="PAUSED")
    archive(session_factory, su, w)
    with pytest.raises(AppError) as info:
        restore(session_factory, su, w, expected=row(su, w)["version"] + 3)
    assert info.value.status_code == 409 and info.value.code == "conflict"
    assert row(su, w)["status"] == "ARCHIVED"


def test_member_cannot_restore_an_activated_campaign(session_factory, su, producer) -> None:
    w = world(su, status="PAUSED")
    archive(session_factory, su, w)
    with pytest.raises(AppError) as info:
        restore(session_factory, su, w, "MEMBER")
    assert info.value.status_code == 403
    assert row(su, w)["status"] == "ARCHIVED"


def test_cross_tenant_restore_is_not_found(session_factory, su, producer) -> None:
    mine = draft_world(su)
    theirs = world(su, status="PAUSED")
    archive(session_factory, su, theirs)
    session, ctx = api(session_factory, mine)
    try:
        with pytest.raises(AppError) as info:
            CampaignService(session).unarchive_campaign(ctx, theirs.campaign_id, camp(su, theirs)["version"])
        assert info.value.status_code == 404
    finally:
        session.close()
    assert row(su, theirs)["status"] == "ARCHIVED"


@pytest.mark.parametrize(
    ("activated", "target"),
    [(True, "RUNNING"), (True, "SCHEDULED"), (True, "DRAFT"), (False, "PAUSED"), (False, "RUNNING")],
)
def test_the_database_guard_refuses_every_other_exit_from_archived(session_factory, su, producer, activated, target) -> None:
    w = world(su, status="PAUSED") if activated else draft_world(su)
    archive(session_factory, su, w)
    session, _ = api(session_factory, w, "OWNER")
    try:
        with pytest.raises(DBAPIError):
            session.execute(
                text("UPDATE public.campaigns SET status=:s, archived_at=NULL WHERE id=:id"),
                {"s": target, "id": str(w.campaign_id)},
            )
    finally:
        session.rollback()
        session.close()
    assert row(su, w)["status"] == "ARCHIVED"


# ---------------------------------------------------------------------------
# nothing sends until Resume; Resume + reconcile release the work again
# ---------------------------------------------------------------------------


def test_restored_campaign_sends_nothing_until_resume_then_scheduler_claims_again(session_factory, su, producer) -> None:
    w = world(su)
    now = today_at(10)
    message = add_message(su, w, 0, due_at=now - timedelta(hours=1))
    far_future = datetime.now(UTC) + timedelta(days=3)
    assert message in discoverable(session_factory, w, far_future)

    su.execute("SET session_replication_role = replica")
    su.execute("UPDATE public.campaigns SET status='PAUSED' WHERE id=%s", [w.campaign_id])
    su.execute("SET session_replication_role = origin")
    archive(session_factory, su, w)
    restore(session_factory, su, w)

    assert row(su, w)["status"] == "PAUSED"
    assert message not in discoverable(session_factory, w, far_future)
    assert not _claim(session_factory, w, message, far_future).claimed

    out = resume(session_factory, su, w)
    assert out.status == "RUNNING" and row(su, w)["schedule_generation"] == 2
    assert message not in discoverable(session_factory, w, far_future)  # fenced until reconciled

    reconcile(session_factory, w, 2, now)

    assert message in discoverable(session_factory, w, far_future)
    assert _claim(session_factory, w, message, far_future).claimed


# ---------------------------------------------------------------------------
# through the real route
# ---------------------------------------------------------------------------


@pytest.fixture()
def client(session_factory):
    holder: dict[str, tuple[World, str]] = {}

    def override_get_db():
        w, role = holder["as"]
        session, _ = api(session_factory, w, role)
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def override_ctx():
        w, role = holder["as"]
        user = {"OWNER": w.owner, "MANAGER": w.manager, "MEMBER": w.member}[role]
        return WorkspaceContext(workspace_id=w.ws, user_id=user, role_code=role)

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_workspace_context] = override_ctx
    test_client = TestClient(app)
    test_client.holder = holder  # type: ignore[attr-defined]
    yield test_client
    app.dependency_overrides.clear()


def test_unarchive_route_permissions_and_response(client, session_factory, su, producer) -> None:
    w = world(su, status="PAUSED")
    archive(session_factory, su, w)
    url = f"/api/v1/workspaces/{w.ws}/campaigns/{w.campaign_id}/unarchive"
    body = {"expected_version": camp(su, w)["version"]}

    client.holder["as"] = (w, "MEMBER")
    assert client.post(url, json=body).status_code == 403

    client.holder["as"] = (w, "MANAGER")
    response = client.post(url, json=body)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["status"] == "PAUSED" and data["archived_at"] is None and data["is_activated"] is True
