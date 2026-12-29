"""I-118: missing first names were sent as "Dear ,". REAL PostgreSQL (pgserver).

Re-imported lead values reach the emails that are not sent yet, in a running or a
paused campaign; sent, claimed and erased ones never change; a variable that is empty
for leads warns before launch and needs a confirmation from 50%. Runs as the real
app_api / app_worker_general roles; no email is sent.
"""

# ruff: noqa: E402, E501
from __future__ import annotations

import importlib.util
import pathlib
import sys
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

pytest.importorskip("pgserver")
psycopg = pytest.importorskip("psycopg")

import workers.campaigns as campaign_tasks  # here: it configures logging on import
from celery.exceptions import Retry
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.core.errors import AppError
from app.db.context import set_transaction_context
from app.modules.campaigns.activation_service import CampaignActivationService
from app.modules.campaigns.empty_variables import empty_variable_issues
from app.modules.campaigns.leads_sheet import CampaignLeadsSheetService
from app.modules.campaigns.schemas import ActivateIn, ResumeIn
from app.modules.campaigns.sequence_service import SequenceService
from app.modules.leads.service import LeadService
from app.schemas.leads import LeadUpdateIn
from tests.support.pause_support import (
    FakeProducer,
    add_message,
    api,
    audit_count,
    camp,
    draft_world,
    enroll,
    force_status,
    world,
)
from tests.support.real_pg import throwaway_database
from tests.support.real_seed import World, seed_world

pytestmark = pytest.mark.filterwarnings("ignore")
TASK = "campaigns.refresh_lead_data"


def _factory(uri: str):
    engine = create_engine("postgresql+psycopg://" + uri.split("://", 1)[1], future=True)
    return engine, sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)


@pytest.fixture(scope="module")
def uri():
    with throwaway_database() as value:
        yield value


@pytest.fixture(scope="module")
def session_factory(uri):
    engine, factory = _factory(uri)
    yield factory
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
def run_refresh(monkeypatch, session_factory):
    """The real worker task on the throwaway database, its re-queues followed."""
    module = campaign_tasks
    monkeypatch.setattr(module, "SessionLocal", session_factory)

    def run(w: World, **kwargs) -> int:
        calls: list[dict] = []

        def retry(**options):
            calls.append(options["kwargs"])
            raise Retry()

        task = SimpleNamespace(request=SimpleNamespace(id="t", retries=0), retry=retry)
        todo = {"workspace_id": str(w.ws), "campaign_id": str(w.campaign_id), **kwargs}
        runs = 0
        while True:
            runs += 1
            try:
                module.refresh_lead_data.run.__func__(task, **todo)
                return runs
            except Retry:
                todo = calls[-1]

    run.module = module  # type: ignore[attr-defined]
    return run


def future() -> datetime:
    return datetime.now(UTC) + timedelta(days=2)


def message(su, message_id) -> dict:
    cur = su.execute(
        "SELECT status, content_subject, content_body_html, content_digest, due_at, "
        "schedule_generation, rendered_at FROM public.messages WHERE id=%s",
        [message_id],
    )
    return dict(zip([d.name for d in cur.description], cur.fetchone(), strict=True))


def frozen(su, enrollment) -> dict:
    return su.execute(
        "SELECT frozen_variables FROM public.campaign_enrollments WHERE id=%s", [enrollment]
    ).fetchone()[0]


def name_lead(su, w: World, i: int, first_name: str | None) -> None:
    """What a re-import does to the lead (contact_revision moves by trigger)."""
    su.execute("UPDATE public.leads SET first_name=%s WHERE id=%s", [first_name, w.lead_ids[i]])


def refresh_api(session_factory, w: World, role: str = "MANAGER"):
    session, ctx = api(session_factory, w, role)
    try:
        return CampaignLeadsSheetService(session).refresh_lead_data(ctx, w.campaign_id)
    finally:
        session.close()


# ---------------------------------------------------------------------------
# refresh: only what is not sent yet
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", ["RUNNING", "PAUSED"])
def test_refresh_rerenders_unsent_emails_and_changes_nothing_else(session_factory, su, run_refresh, status) -> None:
    w = world(su, members=3)
    e0 = enroll(su, w, 0)
    sent = add_message(su, w, 0, enrollment=e0, status="SENT", due_at=datetime.now(UTC) - timedelta(days=1))
    follow_up = add_message(su, w, 0, enrollment=e0, step=w.step2, due_at=future())
    claimed = add_message(su, w, 1, status="QUEUED", due_at=datetime.now(UTC))
    unedited = add_message(su, w, 2, due_at=future())
    if status == "PAUSED":
        force_status(su, w, "PAUSED")
    before = {m: message(su, m) for m in (sent, follow_up, claimed, unedited)}
    campaign_before = camp(su, w)
    name_lead(su, w, 0, "Asha")
    name_lead(su, w, 1, "Ravi")

    run_refresh(w)

    after = message(su, follow_up)
    assert "<p>Hi Asha,</p>" in after["content_body_html"]
    assert after["content_digest"] != before[follow_up]["content_digest"]
    for key in ("status", "due_at", "schedule_generation", "rendered_at"):
        assert after[key] == before[follow_up][key]
    for untouched in (sent, claimed, unedited):
        assert message(su, untouched) == before[untouched]
    assert frozen(su, e0)["first_name"] == "Asha"
    assert camp(su, w) == campaign_before  # status, version and generation
    assert audit_count(su, w, "campaign.lead_data_refreshed") == 1

    run_refresh(w, trigger="lead_change")  # nothing new: no write, no second audit row
    assert message(su, follow_up) == after
    assert audit_count(su, w, "campaign.lead_data_refreshed") == 1


def test_refresh_never_touches_an_erased_lead(session_factory, su, run_refresh) -> None:
    w = world(su, members=1)
    enrollment = enroll(su, w, 0)
    unsent = add_message(su, w, 0, enrollment=enrollment, due_at=future())
    name_lead(su, w, 0, "Asha")
    su.execute("SET session_replication_role = replica")
    su.execute(
        "UPDATE public.leads SET erased_at=now(), status='ARCHIVED', archived_at=now() WHERE id=%s", [w.lead_ids[0]]
    )
    su.execute("SET session_replication_role = origin")
    before, frozen_before = message(su, unsent), frozen(su, enrollment)

    run_refresh(w)

    assert message(su, unsent) == before
    assert frozen(su, enrollment) == frozen_before


def test_refresh_works_through_a_large_campaign_in_chunks(session_factory, su, run_refresh, monkeypatch) -> None:
    monkeypatch.setattr(run_refresh.module, "BATCH_SIZE", 2)
    w = world(su, members=5)
    messages = [add_message(su, w, i, due_at=future()) for i in range(5)]
    for i in range(5):
        name_lead(su, w, i, f"Name{i}")
    assert run_refresh(w) >= 3
    for i, m in enumerate(messages):
        assert f"Hi Name{i}," in message(su, m)["content_body_html"]
    audit = su.execute(
        "SELECT after_state FROM public.audit_events WHERE target_id=%s AND action='campaign.lead_data_refreshed'",
        [w.campaign_id],
    ).fetchall()
    assert [a[0] for a in audit] == [{"trigger": "manual", "leads_refreshed": 5, "emails_updated": 5}]


@pytest.mark.parametrize("status", ["COMPLETED", "ARCHIVED"])
def test_refresh_does_nothing_for_a_finished_campaign(session_factory, su, run_refresh, status) -> None:
    w = world(su, members=1)
    enrollment = enroll(su, w, 0)
    name_lead(su, w, 0, "Asha")
    force_status(su, w, status)
    run_refresh(w)
    assert frozen(su, enrollment)["first_name"] == "Sarah"


def test_without_campaign_the_task_fans_out_to_the_leads_live_campaigns(session_factory, su, run_refresh, monkeypatch) -> None:
    w, idle = world(su, members=2), world(su, members=1)
    enroll(su, w, 0)
    enroll(su, idle, 0)
    sent: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        run_refresh.module.celery_app, "send_task", lambda name, kwargs=None, **o: sent.append((name, kwargs or {}))
    )
    run_refresh(w, campaign_id=None, lead_ids=[str(w.lead_ids[0])], trigger="lead_change")
    assert [(name, k["campaign_id"], k["lead_ids"]) for name, k in sent] == [
        (TASK, str(w.campaign_id), [str(w.lead_ids[0])])
    ]


# ---------------------------------------------------------------------------
# the database guard (migration 0062)
# ---------------------------------------------------------------------------


def _rewrite(session_factory, w: World, message_id, *, setting: str = "app.lead_refresh", extra: str = "") -> None:
    session = session_factory()
    try:
        session.execute(text("SET LOCAL ROLE app_worker_general"))
        set_transaction_context(session, workspace_id=w.ws)
        session.execute(text("SELECT set_config(:s, 'on', true)"), {"s": setting})
        session.execute(
            text(f"UPDATE public.messages SET content_body_html='<p>x</p>', content_digest=:d{extra} WHERE id=:id"),
            {"d": "c" * 64, "id": str(message_id)},
        )
        session.commit()
    finally:
        session.rollback()
        session.close()


def test_guard_allows_only_content_of_an_unsent_message_with_the_switch(session_factory, su) -> None:
    w = world(su, members=1)
    m = add_message(su, w, 0, due_at=future())
    with pytest.raises(Exception, match="snapshot is immutable"):
        _rewrite(session_factory, w, m, setting="app.unrelated")
    with pytest.raises(Exception, match="snapshot is immutable"):
        _rewrite(session_factory, w, m, extra=", frozen_sender_address='someone@else.test'")
    _rewrite(session_factory, w, m)
    assert message(su, m)["content_body_html"] == "<p>x</p>"


@pytest.mark.parametrize("pin", ["rfc", "claimed", "attempt", "sent", "completed"])
def test_guard_refuses_once_sent_or_claimed_or_finished(session_factory, su, pin) -> None:
    w = world(su, members=1)
    m = add_message(su, w, 0, due_at=future())
    su.execute("SET session_replication_role = replica")
    if pin == "rfc":
        su.execute("UPDATE public.messages SET rfc_message_id='<x@y>' WHERE id=%s", [m])
    elif pin == "claimed":
        su.execute("UPDATE public.messages SET dispatch_origin='SCHEDULED' WHERE id=%s", [m])
    elif pin == "attempt":
        su.execute(
            "INSERT INTO public.message_attempts (workspace_id, message_id, mailbox_id, ordinal, invocation_owner, "
            "credential_generation, authorization_deadline, dispatch_generation) "
            "VALUES (%s,%s,%s,1,'t',1,now()+interval '1 minute',1)",
            [w.ws, m, w.mailbox_id],
        )
    elif pin == "sent":
        su.execute("UPDATE public.messages SET status='SENT', accepted_at=now() WHERE id=%s", [m])
    su.execute("SET session_replication_role = origin")
    if pin == "completed":
        force_status(su, w, "COMPLETED")
    with pytest.raises(Exception, match="snapshot is immutable"):
        _rewrite(session_factory, w, m)


def test_before_the_migration_values_refresh_but_no_email_is_rewritten(monkeypatch, caplog) -> None:
    module = campaign_tasks
    with throwaway_database(up_to=61) as old_uri, psycopg.connect(old_uri, autocommit=True) as conn:
        engine, factory = _factory(old_uri)
        monkeypatch.setattr(module, "SessionLocal", factory)
        w = world(conn, members=1)
        enrollment = enroll(conn, w, 0)
        m = add_message(conn, w, 0, enrollment=enrollment, due_at=future())
        before = message(conn, m)
        name_lead(conn, w, 0, "Asha")
        module.refresh_lead_data.run.__func__(
            SimpleNamespace(request=SimpleNamespace(id="t", retries=0)), str(w.ws), str(w.campaign_id)
        )
        assert frozen(conn, enrollment)["first_name"] == "Asha"
        assert message(conn, m) == before
        engine.dispose()
    assert "migration_0062_missing" in caplog.text


# ---------------------------------------------------------------------------
# the action, and the automatic refresh after a lead edit
# ---------------------------------------------------------------------------


def test_action_records_who_asked_and_queues_the_worker(session_factory, su, producer) -> None:
    w = world(su, members=1)
    refresh_api(session_factory, w)
    assert [(n, k) for n, k, _ in producer.sent] == [
        (TASK, {"workspace_id": str(w.ws), "campaign_id": str(w.campaign_id), "trigger": "manual"})
    ]
    assert su.execute(
        "SELECT actor_id FROM public.audit_events WHERE target_id=%s AND action='campaign.lead_data_refresh_requested'",
        [w.campaign_id],
    ).fetchone()[0] == w.manager


def test_action_is_refused_for_drafts_and_other_workspaces(session_factory, su, producer) -> None:
    with pytest.raises(AppError) as draft:
        refresh_api(session_factory, draft_world(su))
    assert draft.value.status_code == 409
    w, other = world(su, members=1), world(su, members=1)
    session, ctx = api(session_factory, other)
    try:
        with pytest.raises(AppError) as foreign:
            CampaignLeadsSheetService(session).refresh_lead_data(ctx, w.campaign_id)
        assert foreign.value.status_code == 404
    finally:
        session.close()
    assert producer.sent == []


@pytest.mark.parametrize("enrolled", [True, False])
def test_editing_a_lead_refreshes_its_live_campaigns(session_factory, su, producer, enrolled) -> None:
    w = world(su, members=1)
    if enrolled:
        enroll(su, w, 0)
    session, ctx = api(session_factory, w)
    try:
        version = su.execute("SELECT version FROM public.leads WHERE id=%s", [w.lead_ids[0]]).fetchone()[0]
        out = LeadService(session).update_lead(
            ctx, w.lead_ids[0], LeadUpdateIn(expected_version=version, first_name="Asha")
        )
        session.commit()
    finally:
        session.close()
    assert out.first_name == "Asha"
    expected = {"workspace_id": str(w.ws), "lead_ids": [str(w.lead_ids[0])], "trigger": "lead_change"}
    assert [(n, k) for n, k, _ in producer.sent] == ([(TASK, expected)] if enrolled else [])


# ---------------------------------------------------------------------------
# empty variables: warning, confirmation, preview
# ---------------------------------------------------------------------------


def issues(session_factory, w: World):
    session, ctx = api(session_factory, w)
    try:
        return empty_variable_issues(session, ctx.workspace_id, w.campaign_id)
    finally:
        session.close()


def activate(session_factory, su, w: World, **kwargs):
    session, ctx = api(session_factory, w)
    try:
        return CampaignActivationService(session).activate(
            ctx, w.campaign_id, ActivateIn(expected_version=camp(su, w)["version"], **kwargs), str(uuid.uuid4())
        )
    finally:
        session.close()


def set_body(su, w: World, body: str) -> None:
    su.execute("SET session_replication_role = replica")
    su.execute(
        "UPDATE public.sequence_steps SET email_body_html=%s WHERE sequence_id=%s AND kind='EMAIL'",
        [body, w.sequence_id],
    )
    su.execute("SET session_replication_role = origin")


def test_issue_counts_leads_and_needs_confirmation_from_half(session_factory, su) -> None:
    w = world(su, members=4)
    for i in range(4):
        enroll(su, w, i)
    assert issues(session_factory, w) == []
    name_lead(su, w, 0, None)
    (one,) = issues(session_factory, w)
    assert one.message.startswith("1 of 4 leads has no first name.")
    assert (one.code, one.requires_confirmation) == ("variable_empty", False)
    name_lead(su, w, 1, "  ")  # blank counts as empty, as it does when rendering
    (half,) = issues(session_factory, w)
    assert half.message.startswith("2 of 4 leads have no first name.")
    assert half.requires_confirmation

    set_body(su, w, "<p>Hi {{ first_name | there }},</p>")
    assert issues(session_factory, w) == []  # a fallback covers it
    set_body(su, w, "<p>Hi {{first_name|}}, {{custom.industry}}</p>")
    assert [i.message.split(".")[0] for i in issues(session_factory, w)] == [
        '4 of 4 leads have no custom field "industry"',
        "2 of 4 leads have no first name",
    ]


def test_only_leads_who_still_get_an_email_using_the_variable_are_counted(session_factory, su) -> None:
    w = world(su, members=2)
    for i in range(2):
        enroll(su, w, i)
        name_lead(su, w, i, None)
    su.execute("SET session_replication_role = replica")
    su.execute("UPDATE public.sequence_steps SET email_body_html='<p>Hello</p>' WHERE id=%s", [w.step2])
    # Lead 0 is past the only email that greets by name.
    su.execute(
        "UPDATE public.campaign_enrollments SET next_step_id=%s, next_sequence_position=3 WHERE lead_id=%s",
        [w.step2, w.lead_ids[0]],
    )
    su.execute("SET session_replication_role = origin")
    assert issues(session_factory, w)[0].message.startswith("1 of 1 leads has no first name.")
    # A same-thread email does not use its own subject.
    su.execute("SET session_replication_role = replica")
    su.execute("UPDATE public.sequence_steps SET email_body_html='<p>Hello</p>' WHERE id=%s", [w.step1])
    su.execute(
        "UPDATE public.sequence_steps SET email_subject='For {{first_name}}', email_same_thread=true WHERE id=%s",
        [w.step2],
    )
    su.execute("SET session_replication_role = origin")
    assert issues(session_factory, w) == []


def test_a_personalized_campaign_counts_and_previews_the_captured_values(session_factory, su) -> None:
    w = seed_world(su, running=False, enroll_first=False, members=2)
    name_lead(su, w, 0, None)  # still "Lead0" in the snapshot its emails are written from
    assert issues(session_factory, w) == []
    session, ctx = api(session_factory, w)
    try:
        page = SequenceService(session).list_preview_recipients(ctx, w.campaign_id, limit=10, after_ordinal=None)
    finally:
        session.close()
    assert page.items[0].first_name == "Lead0"


def test_erased_and_archived_leads_are_not_counted(session_factory, su) -> None:
    w = world(su, members=2)
    for i in range(2):
        enroll(su, w, i)
    name_lead(su, w, 0, None)
    su.execute("UPDATE public.leads SET status='ARCHIVED', archived_at=now() WHERE id=%s", [w.lead_ids[0]])
    assert issues(session_factory, w) == []


def test_launch_is_blocked_until_confirmed(session_factory, su, producer) -> None:
    w = draft_world(su)
    su.execute("SET session_replication_role = replica")
    su.execute(
        "UPDATE public.mailboxes SET connection_state='CONNECTED', health_state='HEALTHY', provider_account_id='a', "
        "connected_generation=current_connection_generation WHERE id=%s", [w.mailbox_id],
    )
    su.execute("SET session_replication_role = origin")
    name_lead(su, w, 0, None)
    with pytest.raises(AppError) as refused:
        activate(session_factory, su, w)
    assert refused.value.code == "empty_variables_unconfirmed"
    assert "1 of 1 leads has no first name" in refused.value.message
    assert camp(su, w)["status"] == "DRAFT"
    assert activate(session_factory, su, w, confirm_empty_variables=True).status == "RUNNING"


def test_resume_is_blocked_until_confirmed(session_factory, su, producer) -> None:
    w = world(su, status="PAUSED", members=1)
    enroll(su, w, 0)
    name_lead(su, w, 0, None)

    def resume(**kwargs):
        session, ctx = api(session_factory, w)
        try:
            return CampaignActivationService(session).resume(
                ctx, w.campaign_id, ResumeIn(expected_version=camp(su, w)["version"], **kwargs)
            )
        finally:
            session.close()

    with pytest.raises(AppError) as refused:
        resume()
    assert refused.value.code == "empty_variables_unconfirmed"
    assert camp(su, w)["status"] == "PAUSED"
    assert resume(confirm_empty_variables=True).status == "RUNNING"


def test_preview_shows_the_leads_current_values(session_factory, su) -> None:
    w = world(su, members=2)
    name_lead(su, w, 0, "Asha")
    session, ctx = api(session_factory, w)
    try:
        page = SequenceService(session).list_preview_recipients(ctx, w.campaign_id, limit=10, after_ordinal=None)
    finally:
        session.close()
    assert [r.first_name for r in page.items] == ["Asha", "Lead1"]


# ---------------------------------------------------------------------------
# the one-off script
# ---------------------------------------------------------------------------


def _script():
    path = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "i118_refresh_lead_data.py"
    spec = importlib.util.spec_from_file_location("i118_refresh_lead_data", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up
    spec.loader.exec_module(module)
    return module


def test_script_dry_run_changes_nothing_then_apply_fixes_the_campaign(session_factory, su) -> None:
    w = world(su, members=3)
    unsent = [add_message(su, w, i, due_at=future()) for i in range(3)]
    name_lead(su, w, 0, "Asha")
    name_lead(su, w, 1, "Ravi")
    name_lead(su, w, 2, None)
    before = [message(su, m) for m in unsent]

    script = _script()
    dry = script.run(session_factory, w.campaign_id, apply=False)
    assert (dry.leads, dry.leads_refreshed, dry.emails_updated) == (3, 3, 3)
    assert [i.message.split(".")[0] for i in dry.issues] == ["1 of 3 leads has no first name"]
    assert [message(su, m) for m in unsent] == before
    assert audit_count(su, w, "campaign.lead_data_refreshed") == 0

    applied = script.run(session_factory, w.campaign_id, apply=True)
    assert (applied.leads_refreshed, applied.emails_updated) == (3, 3)
    assert "Hi Asha," in message(su, unsent[0])["content_body_html"]
    assert "Hi Ravi," in message(su, unsent[1])["content_body_html"]
    assert audit_count(su, w, "campaign.lead_data_refreshed") == 1

    again = script.run(session_factory, w.campaign_id, apply=True)
    assert (again.leads_refreshed, again.emails_updated) == (0, 0)


def test_script_reports_an_unknown_campaign(session_factory, su) -> None:
    with pytest.raises(SystemExit, match="not found"):
        _script().run(session_factory, uuid.uuid4(), apply=False)
