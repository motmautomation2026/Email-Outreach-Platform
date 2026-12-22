"""I-92: an erased lead is never enrolled, rendered or sent, against a REAL
PostgreSQL (pgserver).

Planning excludes erased leads from a captured audience (the "Retry preparation
after a bulk delete" path seen in production), erasure cancels and redacts what is
already planned, the send gate refuses an erased lead whatever planning left
behind, and the repair script cleans up rows made before the fix. No email is sent.
"""

# ruff: noqa: E402, E501, F401, F811
from __future__ import annotations

import importlib.util
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

pytest.importorskip("pgserver")
psycopg = pytest.importorskip("psycopg")

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.db.context import set_transaction_context
from app.modules.campaigns.supplement_service import SupplementService
from app.modules.campaigns.worker_repository import CampaignWorkerRepository
from app.modules.erasure.service import ErasureService
from tests.support.pause_support import (
    add_message,
    api,
    discoverable,
    enroll,
    msg,
    world,
)
from tests.test_campaign_supplement_real_db import (  # fixtures + helpers
    new_lead,
    paused,
    producer,
    run_capture,
    select,
    session_factory,
    start_enroll,
    su,
    supplements,
    uri,
    workers,
)
from tests.test_mailbox_gate_real_db import _send

pytestmark = pytest.mark.filterwarnings("ignore")

_PATH = Path(__file__).resolve().parents[1] / "scripts" / "i92_erased_lead_repair.py"
_spec = importlib.util.spec_from_file_location("i92_repair", _PATH)
assert _spec and _spec.loader
repair_mod = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = repair_mod
_spec.loader.exec_module(repair_mod)
run_repair = repair_mod.run

PAST = timedelta(minutes=1)


def erase(session_factory, su, w, lead) -> None:
    address = su.execute("SELECT original_address FROM public.leads WHERE id=%s", [lead]).fetchone()[0]
    session, ctx = api(session_factory, w, "OWNER")
    try:
        ErasureService(session).erase_lead(ctx, lead, address)
    finally:
        session.close()


def rows(su, sql: str, *params):
    cur = su.execute(sql, list(params))
    names = [d.name for d in cur.description]
    return [dict(zip(names, r, strict=True)) for r in cur.fetchall()]


def enrollments_of(su, lead) -> list[dict]:
    return rows(su, "SELECT id, state, stop_reason, frozen_destination, frozen_variables FROM public.campaign_enrollments WHERE lead_id=%s", lead)


def messages_of(su, lead) -> list[dict]:
    return rows(
        su,
        "SELECT m.id, m.status, m.terminal_reason, m.content_subject, m.content_body_html, m.frozen_destination "
        "FROM public.messages m JOIN public.campaign_enrollments e ON e.id = m.enrollment_id WHERE e.lead_id=%s",
        lead,
    )


def as_planner(su, sql: str, *params) -> None:
    """What the pre-fix planner could leave behind, written past the guards."""
    su.execute("SET session_replication_role = replica")
    su.execute(sql, list(params))
    su.execute("SET session_replication_role = origin")


def queued_for_erased_lead(su, w, i: int) -> uuid.UUID:
    """An ACTIVE enrollment and a QUEUED message for lead i, made after it was
    erased, with the real address kept (as when it was suppressed at erasure and
    the suppression was later released)."""
    message = add_message(su, w, i, status="QUEUED", due_at=datetime.now(UTC) - PAST)
    as_planner(su, "UPDATE public.recipient_addresses SET canonical_address=%s WHERE id=%s", f"lead{i}@target{i}.test", w.address_ids[i])
    return message


# ---------------------------------------------------------------------------
# planning
# ---------------------------------------------------------------------------


def test_retry_after_erasure_never_enrolls_or_renders_the_erased_lead(session_factory, su, producer, workers) -> None:
    """Production I-92: captured audience, ENROLL failed, leads bulk-deleted, then
    "Retry preparation" enrolled and rendered them."""
    w = paused(su)
    gone, kept = new_lead(su, w, "gone")[0], new_lead(su, w, "kept")[0]
    out = select(session_factory, w, [gone, kept])
    run_capture(workers, session_factory, w, out.id)
    start_enroll(session_factory, w, out.id)
    as_planner(su, "UPDATE public.campaign_planning_jobs SET state='FAILED', error_reason='boom' WHERE audience_id=%s AND phase='ENROLL'", out.id)

    erase(session_factory, su, w, gone)

    producer.sent.clear()
    session, ctx = api(session_factory, w)
    try:
        SupplementService(session).retry(ctx, w.campaign_id, out.id)
        session.commit()
    finally:
        session.close()
    retry_kwargs = next(k for n, k, _ in producer.sent if n == "campaigns.retry_planning_job")
    workers.sent.clear()
    workers.retry_planning_job.apply(kwargs=retry_kwargs).get()
    workers.enroll_activation_chunk.apply(kwargs=next(k for n, k in workers.sent if n == "campaigns.enroll_activation_chunk")).get()
    workers.render_messages_chunk.apply(kwargs=next(k for n, k in workers.sent if n == "campaigns.render_messages_chunk")).get()

    assert enrollments_of(su, gone) == [] and messages_of(su, gone) == []
    assert [m["status"] for m in messages_of(su, kept)] == ["SCHEDULED"]
    (result,) = supplements(session_factory, w)
    assert (result.enroll_state, result.render_state) == ("READY", "READY")
    assert (result.enrolled_count, result.skipped_count) == (1, 1)


def test_reopen_never_appends_an_email_for_an_erased_lead(session_factory, su) -> None:
    w = world(su, status="PAUSED", members=2)
    for i in (0, 1):
        e = enroll(su, w, i)
        add_message(su, w, i, enrollment=e, status="SENT", due_at=datetime.now(UTC) - timedelta(days=4))
        as_planner(su, "UPDATE public.campaign_enrollments SET state='COMPLETED', next_step_id=NULL WHERE id=%s", e)
    erase(session_factory, su, w, w.lead_ids[0])

    session = session_factory()
    try:
        set_transaction_context(session, workspace_id=w.ws)
        found = CampaignWorkerRepository(session).fetch_reopen_candidates(workspace_id=w.ws, campaign_id=w.campaign_id, limit=50)
    finally:
        session.rollback()
        session.close()
    lead_of = {r["id"]: r["lead_id"] for r in rows(su, "SELECT id, lead_id FROM public.campaign_enrollments WHERE campaign_id=%s", w.campaign_id)}
    assert [lead_of[r["enrollment_id"]] for r in found] == [w.lead_ids[1]]


# ---------------------------------------------------------------------------
# erasure
# ---------------------------------------------------------------------------


def test_erasing_a_lead_with_scheduled_emails_cancels_and_redacts_them_and_they_never_send(session_factory, su) -> None:
    w = world(su, members=2)
    message = add_message(su, w, 0, due_at=datetime.now(UTC) - PAST)
    assert message in discoverable(session_factory, w, datetime.now(UTC))

    erase(session_factory, su, w, w.lead_ids[0])

    (e,) = enrollments_of(su, w.lead_ids[0])
    assert (e["state"], e["stop_reason"], e["frozen_variables"]) == ("STOPPED", "ERASED", {})
    assert e["frozen_destination"].endswith("@erased.invalid")
    (m,) = messages_of(su, w.lead_ids[0])
    assert (m["status"], m["terminal_reason"], m["content_subject"], m["content_body_html"]) == ("SKIPPED", "erased", "[erased]", "[erased]")
    assert m["frozen_destination"].endswith("@erased.invalid")
    assert message not in discoverable(session_factory, w, datetime.now(UTC) + timedelta(days=1))
    # Even a stray task for it is a no-op, never a send.
    assert _send(session_factory, w, message).outcome == "NOOP"


# ---------------------------------------------------------------------------
# send gate
# ---------------------------------------------------------------------------


def test_the_send_gate_refuses_an_erased_lead_even_if_a_message_exists(session_factory, su) -> None:
    w = world(su, members=2)
    erase(session_factory, su, w, w.lead_ids[0])
    message = queued_for_erased_lead(su, w, 0)

    outcome = _send(session_factory, w, message)

    assert (outcome.outcome, outcome.reason) == ("SKIPPED", "erased")
    after = rows(su, "SELECT status, terminal_reason FROM public.messages WHERE id=%s", message)[0]
    assert after == {"status": "SKIPPED", "terminal_reason": "erased"}
    assert not rows(su, "SELECT 1 FROM public.message_attempts WHERE message_id=%s", message)


def test_without_migration_0057_the_gate_still_refuses_an_erasure_placeholder(session_factory, su) -> None:
    w = world(su, members=1)
    erase(session_factory, su, w, w.lead_ids[0])
    message = add_message(su, w, 0, status="QUEUED", due_at=datetime.now(UTC) - PAST)
    # As the pre-fix planner made it: enrollment and email both took the placeholder.
    placeholder = su.execute("SELECT canonical_address FROM public.recipient_addresses WHERE id=%s", [w.address_ids[0]]).fetchone()[0]
    as_planner(su, "UPDATE public.campaign_enrollments SET frozen_destination=%s WHERE lead_id=%s", placeholder, w.lead_ids[0])
    as_planner(su, "UPDATE public.messages SET frozen_destination=%s WHERE id=%s", placeholder, message)
    su.execute("REVOKE SELECT (id, workspace_id, erased_at) ON public.leads FROM app_worker_send")
    try:
        outcome = _send(session_factory, w, message)
    finally:
        su.execute("GRANT SELECT (id, workspace_id, erased_at) ON public.leads TO app_worker_send")
    assert (outcome.outcome, outcome.reason) == ("SKIPPED", "erased")


def test_the_send_role_cannot_read_lead_personal_data(su) -> None:
    assert su.execute("SELECT has_column_privilege('app_worker_send', 'public.leads', 'erased_at', 'SELECT')").fetchone()[0]
    for column in ("original_address", "canonical_address", "first_name", "custom_fields"):
        assert not su.execute("SELECT has_column_privilege('app_worker_send', 'public.leads', %s, 'SELECT')", [column]).fetchone()[0]


# ---------------------------------------------------------------------------
# repair script
# ---------------------------------------------------------------------------


def test_repair_dry_run_changes_nothing_then_apply_cancels_and_redacts(session_factory, su) -> None:
    w = world(su, status="PAUSED", members=4)
    for i in (0, 1, 3):
        erase(session_factory, su, w, w.lead_ids[i])
    # Left behind by the pre-fix planner: two scheduled, one in flight, one healthy lead.
    bad = [add_message(su, w, i, due_at=datetime.now(UTC) + timedelta(hours=1)) for i in (0, 1)]
    flying = add_message(su, w, 3, status="QUEUED", due_at=datetime.now(UTC) - PAST)
    healthy = add_message(su, w, 2, due_at=datetime.now(UTC) + timedelta(hours=1))

    dry = run_repair(session_factory, apply=False)
    counts = dry.campaigns[w.campaign_id]
    assert (counts.enrollments, counts.active, counts.unsent, counts.in_flight) == (3, 3, 2, 1)
    # The module database holds other tests' workspaces too: look at this one's leads.
    assert {w.lead_ids[0], w.lead_ids[1]} <= set(dry.erased) and w.lead_ids[3] not in dry.erased
    assert dry.refused[w.lead_ids[3]] == "erasure:in_flight"
    assert dry.owners[w.ws] == w.owner
    assert [msg(su, m)["status"] for m in bad] == ["SCHEDULED", "SCHEDULED"]  # rolled back

    applied = run_repair(session_factory, apply=True)
    assert {w.lead_ids[0], w.lead_ids[1]} <= set(applied.erased)
    for i in (0, 1):
        (e,) = enrollments_of(su, w.lead_ids[i])
        assert (e["state"], e["stop_reason"], e["frozen_variables"]) == ("STOPPED", "ERASED", {})
        (m,) = messages_of(su, w.lead_ids[i])
        assert (m["status"], m["terminal_reason"], m["content_subject"]) == ("SKIPPED", "erased", "[erased]")
        assert m["frozen_destination"].endswith("@erased.invalid")
    assert msg(su, flying)["status"] == "QUEUED"  # reconciled first, never declared unsent
    assert msg(su, healthy)["status"] == "SCHEDULED"

    again = run_repair(session_factory, apply=False)
    assert w.campaign_id not in again.campaigns or again.campaigns[w.campaign_id].enrollments == 1  # only the in-flight one


def test_planning_status_shows_members_skipped_by_enroll(session_factory, su) -> None:
    from app.modules.campaigns.activation_service import CampaignActivationService

    w = paused(su)  # its ENROLL job handled 3 members
    enroll(su, w, 0)  # ...but only one was enrolled
    session, ctx = api(session_factory, w)
    try:
        out = CampaignActivationService(session).get_planning_status(ctx, w.campaign_id)
    finally:
        session.close()
    assert (out.enroll.processed_count, out.enroll.skipped_count) == (3, 2)
    assert out.render.skipped_count is None
