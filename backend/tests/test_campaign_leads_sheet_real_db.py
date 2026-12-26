"""Campaign leads sheet (I-87, ADR-0026 §6) against a REAL PostgreSQL (pgserver).

Edits while paused reach the unsent emails on resume and never touch sent ones;
editing a RUNNING campaign is refused; "Remove from campaign" skips only unsent
work and keeps the lead; permissions, workspace isolation, the removed view's
who/when, and a 5,000-lead campaign. Runs as the real app_api /
app_worker_general roles; no email is sent.
"""

# ruff: noqa: E402, E501
from __future__ import annotations

import time as _time
import uuid
from datetime import UTC, datetime, timedelta

import pytest

pytest.importorskip("pgserver")
psycopg = pytest.importorskip("psycopg")

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.api.deps import WorkspaceContext, get_db, get_workspace_context
from app.core.errors import AppError
from app.db.context import set_transaction_context
from app.main import app
from app.modules.campaigns.leads_sheet import (
    CampaignLeadsRemoveIn,
    CampaignLeadsSheetService,
    CampaignLeadUpdateIn,
)
from app.modules.campaigns.worker_repository import CampaignWorkerRepository
from tests.support.pause_support import (
    FakeProducer,
    add_message,
    api,
    camp,
    enroll,
    pause,
    reconcile,
    resume,
    world,
)
from tests.support.real_pg import throwaway_database
from tests.support.real_seed import World, _insert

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


def lead_version(su, lead_id) -> int:
    return su.execute("SELECT version FROM public.leads WHERE id=%s", [lead_id]).fetchone()[0]


def message(su, message_id) -> dict:
    cur = su.execute(
        "SELECT status, terminal_reason, content_subject, content_body_html, content_digest "
        "FROM public.messages WHERE id=%s",
        [message_id],
    )
    return dict(zip([d.name for d in cur.description], cur.fetchone(), strict=True))


def edit(session_factory, su, w: World, i: int, role: str = "MANAGER", **fields):
    session, ctx = api(session_factory, w, role)
    try:
        out = CampaignLeadsSheetService(session).update_lead(
            ctx,
            w.campaign_id,
            w.lead_ids[i],
            CampaignLeadUpdateIn(expected_version=lead_version(su, w.lead_ids[i]), **fields),
        )
        session.commit()
        return out
    finally:
        session.close()


def sheet(session_factory, w: World, role: str = "MANAGER", **kwargs):
    session, ctx = api(session_factory, w, role)
    try:
        return CampaignLeadsSheetService(session).get_sheet(ctx, w.campaign_id, **kwargs)
    finally:
        session.rollback()
        session.close()


def remove(session_factory, w: World, lead_ids, role: str = "MANAGER"):
    session, ctx = api(session_factory, w, role)
    try:
        out = CampaignLeadsSheetService(session).remove_leads(
            ctx, w.campaign_id, CampaignLeadsRemoveIn(lead_ids=lead_ids)
        )
        session.commit()
        return out
    finally:
        session.close()


def run_remove_task(session_factory, w: World, lead_ids) -> dict:
    session = session_factory()
    try:
        set_transaction_context(session, workspace_id=w.ws)
        out = CampaignWorkerRepository(session).remove_leads_from_campaign(
            workspace_id=w.ws, campaign_id=w.campaign_id, lead_ids=[str(i) for i in lead_ids]
        )
        session.commit()
        return out
    finally:
        session.close()


def future() -> datetime:
    return datetime.now(UTC) + timedelta(days=2)


# ---------------------------------------------------------------------------
# inline edit reaches unsent emails, never sent ones
# ---------------------------------------------------------------------------


def test_edit_while_paused_reaches_unsent_email_on_resume_and_sent_is_unchanged(session_factory, su, producer) -> None:
    w = world(su, members=2)
    e0 = enroll(su, w, 0)
    sent = add_message(su, w, 0, enrollment=e0, status="SENT", due_at=datetime.now(UTC) - timedelta(days=1))
    follow_up = add_message(su, w, 0, enrollment=e0, step=w.step2, status="SCHEDULED", due_at=future())
    other = add_message(su, w, 1, status="SCHEDULED", due_at=future())
    sent_before, other_before = message(su, sent), message(su, other)
    assert "Acme" in message(su, follow_up)["content_subject"]  # the captured value

    pause(session_factory, su, w)
    edit(session_factory, su, w, 0, company="NewCo")
    resume(session_factory, su, w)
    summary = reconcile(session_factory, w, camp(su, w)["schedule_generation"], datetime.now(UTC))

    assert summary.rerendered >= 1
    assert message(su, follow_up)["content_subject"] == "A different angle for NewCo"
    assert message(su, sent) == sent_before  # a sent email never changes
    assert message(su, other) == other_before  # an unedited lead keeps its email
    frozen = su.execute("SELECT frozen_variables FROM public.campaign_enrollments WHERE id=%s", [e0]).fetchone()[0]
    assert frozen["company"] == "NewCo"


def test_refresh_feeds_follow_ups_and_first_emails_and_is_skipped_without_the_grant(session_factory, su) -> None:
    w = world(su, members=1)
    e0 = enroll(su, w, 0)
    su.execute("UPDATE public.leads SET company='Later Inc' WHERE id=%s", [w.lead_ids[0]])

    su.execute("REVOKE UPDATE (frozen_variables) ON public.campaign_enrollments FROM app_worker_general")
    try:
        session = session_factory()
        set_transaction_context(session, workspace_id=w.ws)
        assert CampaignWorkerRepository(session).refresh_enrollment_variables(workspace_id=w.ws, enrollment_ids=[e0]) == {}
        session.rollback()
        session.close()
    finally:
        su.execute("GRANT UPDATE (frozen_variables) ON public.campaign_enrollments TO app_worker_general")

    session = session_factory()
    set_transaction_context(session, workspace_id=w.ws)
    fresh = CampaignWorkerRepository(session).refresh_enrollment_variables(workspace_id=w.ws, enrollment_ids=[e0])
    session.commit()
    session.close()
    assert fresh[str(e0)]["company"] == "Later Inc"


def test_edit_is_refused_while_running_over_http(client, su, producer) -> None:
    w = world(su, members=1)
    client.holder["as"] = (w, "MANAGER")
    url = f"/api/v1/workspaces/{w.ws}/campaigns/{w.campaign_id}/leads/{w.lead_ids[0]}"
    response = client.patch(url, json={"company": "Nope", "expected_version": lead_version(su, w.lead_ids[0])})
    assert response.status_code == 409
    assert "Pause the campaign to edit leads" in response.text
    assert su.execute("SELECT company FROM public.leads WHERE id=%s", [w.lead_ids[0]]).fetchone()[0] == "Target0"

    listing = client.get(f"/api/v1/workspaces/{w.ws}/campaigns/{w.campaign_id}/leads-sheet").json()
    assert listing["editable"] is False and listing["read_only_reason"] == "Pause the campaign to edit leads"


def test_edit_rejects_email_changes_and_leads_outside_the_campaign(session_factory, su, producer) -> None:
    w = world(su, members=1)
    pause(session_factory, su, w)
    with pytest.raises(ValueError):
        CampaignLeadUpdateIn(email="new@target.test", expected_version=1)

    stranger = uuid.uuid4()
    su.execute("SET session_replication_role = replica")
    _insert(su, "leads", id=stranger, workspace_id=w.ws, original_address="x@y.test", canonical_address="x@y.test")
    su.execute("SET session_replication_role = origin")
    session, ctx = api(session_factory, w)
    with pytest.raises(AppError) as exc:
        CampaignLeadsSheetService(session).update_lead(
            ctx, w.campaign_id, stranger, CampaignLeadUpdateIn(company="Z", expected_version=1)
        )
    session.rollback()
    session.close()
    assert exc.value.status_code == 404


def test_edit_validates_through_the_lead_service(session_factory, su, producer) -> None:
    w = world(su, members=1)
    pause(session_factory, su, w)
    with pytest.raises(AppError) as exc:
        edit(session_factory, su, w, 0, phone="not a phone")
    assert exc.value.status_code == 422
    edit(session_factory, su, w, 0, custom_fields={"industry": "Steel"})
    row = sheet(session_factory, w).rows[0]
    assert row.custom_fields == {"industry": "Steel"}


# ---------------------------------------------------------------------------
# remove from campaign
# ---------------------------------------------------------------------------


def test_remove_cancels_only_unsent_work_keeps_the_lead_and_is_idempotent(session_factory, su, producer) -> None:
    w = world(su, members=2)
    e0 = enroll(su, w, 0)
    sent = add_message(su, w, 0, enrollment=e0, status="SENT", due_at=datetime.now(UTC) - timedelta(days=1))
    unsent = add_message(su, w, 0, enrollment=e0, step=w.step2, status="SCHEDULED", due_at=future())
    queued = add_message(su, w, 1, status="QUEUED", due_at=datetime.now(UTC))
    pause(session_factory, su, w)

    out = remove(session_factory, w, [w.lead_ids[0], w.lead_ids[1], uuid.uuid4()])
    assert (out.requested, out.removing, out.skipped) == (3, 2, 1)
    tasks = [k for n, k, _ in producer.sent if n == "campaigns.remove_leads"]
    assert len(tasks) == 1 and set(tasks[0]["lead_ids"]) == {str(w.lead_ids[0]), str(w.lead_ids[1])}

    first = run_remove_task(session_factory, w, tasks[0]["lead_ids"])
    assert first == {"enrollments_stopped": 2, "messages_skipped": 1}
    assert message(su, unsent)["status"] == "SKIPPED"
    assert message(su, unsent)["terminal_reason"] == "removed_from_campaign"
    assert message(su, sent)["status"] == "SENT"
    assert message(su, queued)["status"] == "QUEUED"  # past the send gate: not recalled
    assert su.execute("SELECT status FROM public.leads WHERE id=%s", [w.lead_ids[0]]).fetchone()[0] == "ACTIVE"

    assert run_remove_task(session_factory, w, tasks[0]["lead_ids"]) == {"enrollments_stopped": 0, "messages_skipped": 0}
    again = remove(session_factory, w, [w.lead_ids[0]])
    assert again.removing == 0 and again.skipped == 1


def test_removed_view_shows_who_and_when_to_admins_only(session_factory, su, producer) -> None:
    w = world(su, members=2)
    enroll(su, w, 0)
    enroll(su, w, 1)
    pause(session_factory, su, w)
    remove(session_factory, w, [w.lead_ids[0]])
    run_remove_task(session_factory, w, [w.lead_ids[0]])

    owner_view = sheet(session_factory, w, "OWNER", status="REMOVED")
    assert owner_view.total == 1 and owner_view.counts.removed == 1
    row = owner_view.rows[0]
    assert row.lead_id == w.lead_ids[0] and row.status == "REMOVED"
    assert row.removed_by == w.manager and row.removed_at is not None

    manager_view = sheet(session_factory, w, "MANAGER", status="REMOVED").rows[0]
    assert manager_view.removed_by is None  # audit.read is ADMIN/OWNER only
    assert manager_view.removed_at is not None  # the enrollment's last change


def test_remove_needs_execute_permission_and_refuses_unfinished_planning(client, session_factory, su, producer) -> None:
    w = world(su, members=1)
    enroll(su, w, 0)
    client.holder["as"] = (w, "MEMBER")
    url = f"/api/v1/workspaces/{w.ws}/campaigns/{w.campaign_id}/leads/remove"
    assert client.post(url, json={"lead_ids": [str(w.lead_ids[0])]}).status_code == 403

    activation = su.execute("SELECT activation_id FROM public.campaigns WHERE id=%s", [w.campaign_id]).fetchone()[0]
    su.execute("SET session_replication_role = replica")
    _insert(
        su, "campaign_planning_jobs", workspace_id=w.ws, campaign_id=w.campaign_id,
        activation_id=activation, sequence_id=w.sequence_id, audience_id=w.audience_id,
        phase="ENROLL", state="PENDING", total_count=1,
    )
    su.execute("SET session_replication_role = origin")
    client.holder["as"] = (w, "MANAGER")
    response = client.post(url, json={"lead_ids": [str(w.lead_ids[0])]})
    assert response.status_code == 409 and "lead preparation" in response.text


# ---------------------------------------------------------------------------
# permissions and workspace isolation
# ---------------------------------------------------------------------------


def test_another_workspace_cannot_read_edit_or_remove(client, session_factory, su, producer) -> None:
    mine = world(su, members=1)
    theirs = world(su, members=1)
    enroll(su, theirs, 0)
    pause(session_factory, su, theirs)
    client.holder["as"] = (mine, "OWNER")
    base = f"/api/v1/workspaces/{mine.ws}/campaigns/{theirs.campaign_id}"
    assert client.get(f"{base}/leads-sheet").status_code == 404
    assert client.patch(
        f"{base}/leads/{theirs.lead_ids[0]}", json={"company": "X", "expected_version": 1}
    ).status_code == 404
    assert client.post(f"{base}/leads/remove", json={"lead_ids": [str(theirs.lead_ids[0])]}).status_code == 404
    # Their lead id through my own campaign: not in my campaign.
    pause(session_factory, su, mine)
    own = f"/api/v1/workspaces/{mine.ws}/campaigns/{mine.campaign_id}/leads/{theirs.lead_ids[0]}"
    assert client.patch(own, json={"company": "X", "expected_version": 1}).status_code == 404
    assert su.execute("SELECT company FROM public.leads WHERE id=%s", [theirs.lead_ids[0]]).fetchone()[0] == "Target0"


def test_a_member_without_contacts_manage_cannot_edit(client, su, session_factory, producer, monkeypatch) -> None:
    w = world(su, members=1)
    pause(session_factory, su, w)
    monkeypatch.setitem(
        __import__("app.core.permissions", fromlist=["ROLE_PERMISSIONS"]).ROLE_PERMISSIONS,
        "contacts.manage",
        frozenset({"OWNER", "ADMIN", "MANAGER"}),
    )
    client.holder["as"] = (w, "MEMBER")
    url = f"/api/v1/workspaces/{w.ws}/campaigns/{w.campaign_id}/leads/{w.lead_ids[0]}"
    assert client.patch(url, json={"company": "X", "expected_version": 1}).status_code == 403


# ---------------------------------------------------------------------------
# listing: statuses, filters, sort, columns, scale
# ---------------------------------------------------------------------------


def test_sheet_statuses_counts_search_and_columns(session_factory, su, producer) -> None:
    w = world(su, members=4)
    e0 = enroll(su, w, 0)
    add_message(su, w, 0, enrollment=e0, status="SENT", due_at=datetime.now(UTC) - timedelta(hours=2))
    e1 = enroll(su, w, 1)
    add_message(su, w, 1, enrollment=e1, status="SENT", due_at=datetime.now(UTC) - timedelta(hours=2))
    su.execute("SET session_replication_role = replica")
    _insert(su, "recipient_outcomes", workspace_id=w.ws, enrollment_id=e1, kind="REPLIED", source_key="r1", occurred_at=datetime.now(UTC))
    su.execute("UPDATE public.campaign_audience_members SET eligibility_status='EXCLUDED', exclusion_reason='suppressed' WHERE id=%s", [w.member_ids[3]])
    su.execute("UPDATE public.sequence_steps SET email_body_html=email_body_html || '<p>{{custom.industry}} {{city}}</p>' WHERE id=%s", [w.step1])
    su.execute("SET session_replication_role = origin")
    enroll(su, w, 2)

    out = sheet(session_factory, w, view="all")
    by_lead = {r.lead_id: r for r in out.rows}
    assert by_lead[w.lead_ids[0]].status == "SENT"
    assert by_lead[w.lead_ids[1]].status == "REPLIED"
    assert by_lead[w.lead_ids[2]].status == "WILL_SEND"
    assert by_lead[w.lead_ids[3]].status == "EXCLUDED" and by_lead[w.lead_ids[3]].exclusion_reason == "suppressed"
    assert (out.counts.total, out.counts.sent, out.counts.replied, out.counts.will_send, out.counts.excluded) == (4, 1, 1, 1, 1)
    assert [c.key for c in out.columns] == ["city", "custom.industry"]
    assert by_lead[w.lead_ids[1]].last_activity_at is not None

    found = sheet(session_factory, w, q="target2")
    assert [r.lead_id for r in found.rows] == [w.lead_ids[2]] and found.total == 1
    assert sheet(session_factory, w, status="EXCLUDED").total == 1
    desc = sheet(session_factory, w, sort="email", direction="desc")
    assert [r.email for r in desc.rows] == sorted((r.email for r in desc.rows), reverse=True)


def test_sheet_of_5000_leads_pages_fast(session_factory, su, producer) -> None:
    w = world(su, members=1)
    su.execute("SET session_replication_role = replica")
    su.execute(
        """
        WITH n AS (SELECT g FROM generate_series(1, 5000) g),
        a AS (
            INSERT INTO public.recipient_addresses (id, workspace_id, canonical_address)
            SELECT gen_random_uuid(), %(ws)s, 'bulk' || g || '@scale.test' FROM n RETURNING id, canonical_address
        ),
        l AS (
            INSERT INTO public.leads (id, workspace_id, original_address, canonical_address, first_name, company)
            SELECT gen_random_uuid(), %(ws)s, a.canonical_address, a.canonical_address, 'F' || a.canonical_address, 'Co'
            FROM a RETURNING id, canonical_address
        )
        INSERT INTO public.campaign_audience_members
            (workspace_id, campaign_id, audience_id, lead_id, address_id, capture_ordinal, contact_revision, eligibility_status, frozen_variables)
        SELECT %(ws)s, %(cid)s, %(aud)s, l.id, a.id, 1 + row_number() OVER (), 1, 'ACCEPTED', '{}'::jsonb
        FROM l JOIN a USING (canonical_address)
        """,
        {"ws": w.ws, "cid": w.campaign_id, "aud": w.audience_id},
    )
    su.execute("SET session_replication_role = origin")
    su.execute("ANALYZE")

    started = _time.perf_counter()
    first = sheet(session_factory, w, limit=200)
    last = sheet(session_factory, w, limit=200, offset=4900, sort="company", q="bulk")
    elapsed = _time.perf_counter() - started

    assert first.counts.total == 5001 and first.total == 5001 and len(first.rows) == 200
    assert last.total == 5000 and len(last.rows) == 100
    assert elapsed < 4.0, f"two 5,000-lead pages took {elapsed:.2f}s"


def test_sheet_runs_as_app_api_with_rls(session_factory, su) -> None:
    """The listing reads only through RLS: a context for another workspace sees nothing."""
    w = world(su, members=1)
    session = session_factory()
    session.execute(text("SET LOCAL ROLE app_api"))
    set_transaction_context(session, user_id=w.manager, workspace_id=uuid.uuid4())
    with pytest.raises(AppError) as exc:
        CampaignLeadsSheetService(session).get_sheet(
            WorkspaceContext(workspace_id=w.ws, user_id=w.manager, role_code="MANAGER"), w.campaign_id
        )
    session.rollback()
    session.close()
    assert exc.value.status_code == 404


# ---------------------------------------------------------------------------
# views and live statuses (I-93: production feedback on the sheet)
# ---------------------------------------------------------------------------


def _erase(session_factory, su, w: World, i: int) -> None:
    from app.modules.erasure.service import ErasureService

    address = su.execute("SELECT original_address FROM public.leads WHERE id=%s", [w.lead_ids[i]]).fetchone()[0]
    session, ctx = api(session_factory, w, "OWNER")
    try:
        ErasureService(session).erase_lead(ctx, w.lead_ids[i], address)
    finally:
        session.close()


def test_default_view_shows_current_leads_and_hides_removed_deleted_and_excluded(session_factory, su, producer) -> None:
    w = world(su, members=6)
    for i in range(5):
        enroll(su, w, i)
    su.execute("SET session_replication_role = replica")
    su.execute("UPDATE public.campaign_audience_members SET eligibility_status='EXCLUDED', exclusion_reason='suppressed' WHERE id=%s", [w.member_ids[5]])
    su.execute("SET session_replication_role = origin")
    pause(session_factory, su, w)
    remove(session_factory, w, [w.lead_ids[0]])
    run_remove_task(session_factory, w, [w.lead_ids[0]])
    _erase(session_factory, su, w, 1)

    current = sheet(session_factory, w, "OWNER")
    assert {r.lead_id for r in current.rows} == set(w.lead_ids[2:5])
    assert current.total == 3 and {r.status for r in current.rows} == {"WILL_SEND"}

    gone = sheet(session_factory, w, "OWNER", view="removed")
    by_lead = {r.lead_id: r for r in gone.rows}
    assert set(by_lead) == {w.lead_ids[0], w.lead_ids[1]}
    removed, deleted = by_lead[w.lead_ids[0]], by_lead[w.lead_ids[1]]
    assert (removed.status, removed.removal_reason, removed.removed_by) == ("REMOVED", "removed", w.manager)
    assert (deleted.status, deleted.removal_reason, deleted.removed_by) == ("DELETED", "deleted", w.owner)
    assert deleted.removed_at is not None and deleted.erased

    assert [r.lead_id for r in sheet(session_factory, w, view="excluded").rows] == [w.lead_ids[5]]
    counts = current.counts
    assert (counts.total, counts.will_send, counts.removed, counts.deleted, counts.excluded) == (6, 3, 1, 1, 1)


def test_leads_skipped_at_enroll_are_not_shown_as_will_send(session_factory, su, producer) -> None:
    """Accepted at capture, then archived or unsubscribed, so never enrolled."""
    w = world(su, members=3)
    enroll(su, w, 0)
    su.execute("SET session_replication_role = replica")
    su.execute("UPDATE public.leads SET status='ARCHIVED', archived_at=now() WHERE id=%s", [w.lead_ids[1]])
    _insert(su, "suppressions", workspace_id=w.ws, address_id=w.address_ids[2], reason="MANUAL", status="ACTIVE")
    su.execute("SET session_replication_role = origin")

    by_lead = {r.lead_id: r for r in sheet(session_factory, w, view="all").rows}
    assert by_lead[w.lead_ids[0]].status == "WILL_SEND"
    assert (by_lead[w.lead_ids[1]].status, by_lead[w.lead_ids[1]].removal_reason) == ("REMOVED", "archived")
    assert by_lead[w.lead_ids[2]].status == "UNSUBSCRIBED"


def test_an_explicit_status_filter_wins_over_the_view(session_factory, su, producer) -> None:
    w = world(su, members=2)
    enroll(su, w, 0)
    pause(session_factory, su, w)
    _erase(session_factory, su, w, 1)
    assert [r.status for r in sheet(session_factory, w, status="DELETED").rows] == ["DELETED"]


# ---------------------------------------------------------------------------
# campaigns list card numbers (I-94): the live audience, in one query
# ---------------------------------------------------------------------------


def _list(session_factory, w: World):
    from app.modules.campaigns.service import CampaignService

    session, ctx = api(session_factory, w, "MEMBER")
    statements: list[str] = []
    from sqlalchemy import event

    def count(conn, cursor, statement, *a):
        statements.append(statement)

    event.listen(session.bind, "before_cursor_execute", count)
    try:
        page = CampaignService(session).list_campaigns(ctx, limit=50, cursor=None, query=None, status="ALL")
        return {i.id: i for i in page.items}, statements
    finally:
        event.remove(session.bind, "before_cursor_execute", count)
        session.rollback()
        session.close()


def test_list_card_counts_leads_still_in_the_campaign_like_the_audience_card(session_factory, su, producer) -> None:
    """The Metatie shape: erased leads that were emailed, one real lead emailed, one waiting."""
    w = world(su, members=5)
    sent_at = datetime.now(UTC) - timedelta(days=1)
    enrollments = [enroll(su, w, i) for i in range(4)]
    sent = [add_message(su, w, i, enrollment=enrollments[i], status="SENT", due_at=sent_at) for i in range(3)]
    add_message(su, w, 3, enrollment=enrollments[3], status="SCHEDULED", due_at=future())
    su.execute("SET session_replication_role = replica")
    _insert(su, "recipient_outcomes", workspace_id=w.ws, enrollment_id=enrollments[2], kind="REPLIED", source_key="r94", occurred_at=datetime.now(UTC))
    conv, reply = uuid.uuid4(), uuid.uuid4()
    _insert(su, "conversations", id=conv, workspace_id=w.ws, mailbox_id=w.mailbox_id, latest_activity_at=sent_at)
    _insert(su, "inbound_messages", id=reply, workspace_id=w.ws, mailbox_id=w.mailbox_id, conversation_id=conv, connection_generation=1, provider_message_id="r94", received_at=sent_at, association_status="MATCHED")
    _insert(su, "inbound_outreach_links", workspace_id=w.ws, mailbox_id=w.mailbox_id, inbound_message_id=reply, outbound_message_id=sent[2], campaign_id=w.campaign_id, enrollment_id=enrollments[2], evidence_type="IN_REPLY_TO", confidence="HIGH", status="CONFIRMED", matched_at=sent_at)
    _insert(su, "message_events", workspace_id=w.ws, message_id=sent[2], kind="OPENED", source="pixel", first_occurred_at=sent_at, last_occurred_at=sent_at, qualified_at=sent_at, qualified_count=1)
    su.execute("UPDATE public.campaign_audience_members SET eligibility_status='EXCLUDED', exclusion_reason='suppressed' WHERE id=%s", [w.member_ids[4]])
    su.execute("SET session_replication_role = origin")
    pause(session_factory, su, w)
    _erase(session_factory, su, w, 0)
    _erase(session_factory, su, w, 1)

    counts = sheet(session_factory, w).counts
    live = counts.will_send + counts.sent + counts.replied + counts.bounced
    stats = _list(session_factory, w)[0][w.campaign_id].stats
    assert stats is not None
    assert stats.in_campaign == live == 2  # the replied lead and the waiting one
    assert stats.sent == 3  # every email really sent, erased leads' included
    assert stats.leads_emailed == 3
    # One denominator: of the leads emailed, how many replied / opened.
    assert (stats.replied, stats.reply_rate) == (1, 33.33)
    assert (stats.opened, stats.open_rate) == (1, 33.33)
    assert stats.bounced == 0


def test_list_card_stats_cost_one_query_for_any_number_of_campaigns(session_factory, su, producer) -> None:
    w = world(su, members=1)
    enroll(su, w, 0)
    one = len(_list(session_factory, w)[1])
    other = world(su, members=2)  # another workspace: never in this list
    su.execute("SET session_replication_role = replica")
    for _ in range(3):  # more campaigns in the same workspace
        _insert(su, "campaigns", workspace_id=w.ws, name=f"c-{uuid.uuid4()}", status="DRAFT", creator_id=w.owner)
    su.execute("SET session_replication_role = origin")
    items, statements = _list(session_factory, w)
    assert len(statements) == one
    assert len(items) == 4 and other.campaign_id not in items
    assert items[w.campaign_id].stats.in_campaign == 1
    assert all(i.stats.sent == 0 for i in items.values())
