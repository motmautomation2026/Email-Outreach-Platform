"""I-91: campaign lead preparation must never get stuck, against a REAL PostgreSQL
(pgserver). See docs/adr/0026-planning-recovery-bulk-lead-delete-campaign-leads-sheet.md.

Production: an audience of 97 with one EXCLUDED member at ordinal 26 made ENROLL
write processed_count=97 against total_count=96, which campaign_planning_jobs_
progress_check rejects, so ENROLL failed on every retry. These tests run the real
worker tasks eagerly against the throwaway database. No email is sent.
"""

# ruff: noqa: E402, E501, F401, F811
from __future__ import annotations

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

from sqlalchemy.exc import OperationalError

from app.core.errors import AppError
from app.modules.campaigns.activation_service import CampaignActivationService
from app.modules.campaigns.worker_repository import CampaignWorkerRepository
from app.modules.scheduler.repository import SchedulerRepository
from tests.support.pause_support import api, world
from tests.support.real_seed import World, _insert
from tests.test_campaign_supplement_real_db import (  # fixtures + helpers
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

pytestmark = pytest.mark.filterwarnings("ignore")


def _activation(su, w: World):
    return su.execute(
        "SELECT activation_id FROM public.campaigns WHERE id=%s", [w.campaign_id]
    ).fetchone()[0]


def activated(su, *, members: int, excluded: set[int]) -> World:
    """A PAUSED, activated campaign whose own ENROLL/RENDER jobs are PENDING, with
    the members at `excluded` (0-based) EXCLUDED at capture -- the Metatie shape."""
    w = world(su, status="PAUSED", members=members)
    su.execute("SET session_replication_role = replica")
    su.execute(
        "UPDATE public.campaign_sequences SET status='FROZEN', frozen_at=now(), content_digest=%s WHERE id=%s",
        ["a" * 64, w.sequence_id],
    )
    for i in excluded:
        su.execute(
            "UPDATE public.campaign_audience_members SET eligibility_status='EXCLUDED', "
            "exclusion_reason='invalid_address', frozen_variables='{}'::jsonb WHERE id=%s",
            [w.member_ids[i]],
        )
    su.execute(
        "UPDATE public.campaigns SET planning_status='PENDING' WHERE id=%s", [w.campaign_id]
    )
    for phase in ("ENROLL", "RENDER"):
        _insert(
            su, "campaign_planning_jobs", workspace_id=w.ws, campaign_id=w.campaign_id,
            activation_id=_activation(su, w), sequence_id=w.sequence_id, phase=phase,
            state="PENDING", total_count=members - len(excluded),
        )
    su.execute("SET session_replication_role = origin")
    return w


def own_kwargs(su, w: World) -> dict:
    return {
        "workspace_id": str(w.ws),
        "campaign_id": str(w.campaign_id),
        "activation_id": str(_activation(su, w)),
    }


def own_job(su, w: World, phase: str) -> dict:
    cur = su.execute(
        "SELECT state, processed_count, total_count, error_reason FROM public.campaign_planning_jobs "
        "WHERE campaign_id=%s AND audience_id IS NULL AND phase=%s",
        [w.campaign_id, phase],
    )
    return dict(zip([d.name for d in cur.description], cur.fetchone(), strict=True))


def count(su, sql: str, *params) -> int:
    return su.execute(sql, list(params)).fetchone()[0]


def plan(workers, su, w: World) -> None:
    """ENROLL, then the RENDER it dispatches, as the broker would chain them."""
    workers.sent.clear()
    workers.enroll_activation_chunk.apply(kwargs=own_kwargs(su, w)).get()
    for name, kwargs in list(workers.sent):
        if name == "campaigns.render_messages_chunk":
            workers.render_messages_chunk.apply(kwargs=kwargs).get()


def assert_fully_planned(su, w: World, accepted: int) -> None:
    enroll, render = own_job(su, w, "ENROLL"), own_job(su, w, "RENDER")
    assert (enroll["state"], enroll["processed_count"], enroll["total_count"]) == (
        "READY", accepted, accepted,
    )
    assert render["state"] == "READY"
    assert render["processed_count"] <= render["total_count"]
    assert count(su, "SELECT count(*) FROM public.campaign_enrollments WHERE campaign_id=%s", w.campaign_id) == accepted
    assert count(
        su, "SELECT count(*) FROM public.messages WHERE campaign_id=%s AND status='SCHEDULED'", w.campaign_id
    ) == accepted
    assert count(su, "SELECT count(*) FROM public.campaigns WHERE id=%s AND planning_status='READY'", w.campaign_id) == 1


# ---------------------------------------------------------------------------
# progress units
# ---------------------------------------------------------------------------


def test_an_excluded_member_in_the_middle_still_enrolls_everyone_accepted(su, workers) -> None:
    w = activated(su, members=7, excluded={2})  # ordinal 3 excluded, last accepted is 7
    plan(workers, su, w)
    assert_fully_planned(su, w, 6)


@pytest.mark.parametrize("excluded", [{0}, {4}, {0, 4}])
def test_excluded_first_or_last_member(su, workers, excluded) -> None:
    w = activated(su, members=5, excluded=excluded)
    plan(workers, su, w)
    assert_fully_planned(su, w, 5 - len(excluded))


def test_an_all_excluded_audience_finishes_ready_with_nothing_to_send(su, workers) -> None:
    w = activated(su, members=3, excluded={0, 1, 2})
    plan(workers, su, w)
    enroll = own_job(su, w, "ENROLL")
    assert (enroll["state"], enroll["processed_count"], enroll["total_count"]) == ("READY", 0, 0)
    assert own_job(su, w, "RENDER")["state"] == "READY"
    assert count(su, "SELECT count(*) FROM public.messages WHERE campaign_id=%s", w.campaign_id) == 0


def test_enroll_resumes_after_an_interruption_without_duplicates(su, workers, monkeypatch) -> None:
    monkeypatch.setattr(workers, "BATCH_SIZE", 2)
    w = activated(su, members=7, excluded={1, 4})  # 5 accepted over 3 chunks
    original = CampaignWorkerRepository.insert_enrollments
    calls = {"n": 0}

    def crash_on_second_chunk(self, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise ValueError("worker died")  # permanent: fails at once
        return original(self, **kwargs)

    monkeypatch.setattr(CampaignWorkerRepository, "insert_enrollments", crash_on_second_chunk)
    workers.enroll_activation_chunk.apply(kwargs=own_kwargs(su, w)).get()
    failed = own_job(su, w, "ENROLL")
    assert failed["state"] == "FAILED"
    assert failed["processed_count"] <= failed["total_count"]
    first_chunk = count(su, "SELECT count(*) FROM public.campaign_enrollments WHERE campaign_id=%s", w.campaign_id)
    assert first_chunk == failed["processed_count"] > 0

    workers.sent.clear()
    workers.retry_planning_job.apply(kwargs=own_kwargs(su, w)).get()
    plan(workers, su, w)
    assert_fully_planned(su, w, 5)


def test_add_leads_with_excluded_members_enrolls_every_accepted_one(
    session_factory, su, producer, workers
) -> None:
    from tests.test_campaign_supplement_real_db import new_lead, paused, suppress

    w = paused(su)
    leads, excluded = [], []
    for i in range(6):
        lead, address = new_lead(su, w, f"extra{i}")
        leads.append(lead)
        if i % 2 == 0:
            suppress(su, w, address)
            excluded.append(lead)
    out = select(session_factory, w, leads)
    run_capture(workers, session_factory, w, out.id)
    start_enroll(session_factory, w, out.id)
    kwargs = next(k for n, k, _ in producer.sent if n == "campaigns.enroll_activation_chunk")
    workers.sent.clear()
    workers.enroll_activation_chunk.apply(kwargs=kwargs).get()
    for name, k in list(workers.sent):
        if name == "campaigns.render_messages_chunk":
            workers.render_messages_chunk.apply(kwargs=k).get()

    (result,) = supplements(session_factory, w)
    assert (result.accepted_count, result.excluded_count) == (3, 3)
    assert (result.enroll_state, result.render_state, result.enrolled_count) == ("READY", "READY", 3)


def test_render_that_finds_stranded_messages_raises_its_total_instead_of_failing(
    session_factory, su, producer, workers
) -> None:
    """A supplement's RENDER renders every PLANNED email of the campaign, including
    ones an earlier failed run left behind (I-85), which is more than it was sized for."""
    from tests.test_campaign_supplement_real_db import new_lead

    w = activated(su, members=4, excluded=set())
    workers.enroll_activation_chunk.apply(kwargs=own_kwargs(su, w)).get()  # its RENDER never runs
    assert count(su, "SELECT count(*) FROM public.messages WHERE campaign_id=%s AND status='PLANNED'", w.campaign_id) == 4

    lead, _ = new_lead(su, w, "late")
    out = select(session_factory, w, [lead])
    run_capture(workers, session_factory, w, out.id)
    start_enroll(session_factory, w, out.id)
    kwargs = next(k for n, k, _ in producer.sent if n == "campaigns.enroll_activation_chunk")
    workers.sent.clear()
    workers.enroll_activation_chunk.apply(kwargs=kwargs).get()
    render = next(k for n, k in workers.sent if n == "campaigns.render_messages_chunk")
    workers.render_messages_chunk.apply(kwargs=render).get()

    cur = su.execute(
        "SELECT state, processed_count, total_count FROM public.campaign_planning_jobs WHERE audience_id=%s AND phase='RENDER'",
        [out.id],
    )
    assert cur.fetchone() == ("READY", 5, 5)
    assert count(su, "SELECT count(*) FROM public.messages WHERE campaign_id=%s AND status='PLANNED'", w.campaign_id) == 0


# ---------------------------------------------------------------------------
# transient vs permanent failures
# ---------------------------------------------------------------------------


def _flaky(monkeypatch, failures: int | None):
    """insert_enrollments raises a pooler-style OperationalError `failures` times
    (None = always), then works."""
    original = CampaignWorkerRepository.insert_enrollments
    calls = {"n": 0}

    def flaky(self, **kwargs):
        calls["n"] += 1
        if failures is None or calls["n"] <= failures:
            raise OperationalError(
                "INSERT", {}, Exception("FATAL: Max client connections reached")
            )
        return original(self, **kwargs)

    monkeypatch.setattr(CampaignWorkerRepository, "insert_enrollments", flaky)
    return calls


def test_a_transient_database_error_is_retried_and_then_succeeds(su, workers, monkeypatch) -> None:
    w = activated(su, members=5, excluded={2})
    calls = _flaky(monkeypatch, failures=2)
    plan(workers, su, w)
    assert calls["n"] == 3
    assert_fully_planned(su, w, 4)


def test_a_transient_error_that_persists_fails_after_three_retries_with_a_clear_reason(
    su, workers, monkeypatch
) -> None:
    w = activated(su, members=3, excluded=set())
    calls = _flaky(monkeypatch, failures=None)
    workers.enroll_activation_chunk.apply(kwargs=own_kwargs(su, w)).get()
    assert calls["n"] == 4  # the first try and 3 retries
    job = own_job(su, w, "ENROLL")
    assert job["state"] == "FAILED"
    assert job["error_reason"] == "Database busy, retried 3 times"


def test_a_permanent_error_fails_at_once_with_a_specific_safe_reason(su, workers, monkeypatch) -> None:
    w = activated(su, members=3, excluded=set())
    calls = {"n": 0}

    def broken(self, **kwargs):
        calls["n"] += 1
        raise KeyError("secret-column-name")

    monkeypatch.setattr(CampaignWorkerRepository, "insert_enrollments", broken)
    workers.enroll_activation_chunk.apply(kwargs=own_kwargs(su, w)).get()
    assert calls["n"] == 1
    reason = own_job(su, w, "ENROLL")["error_reason"]
    assert "unexpected error" not in reason.lower()
    assert reason.startswith("Enrolling leads failed")
    assert "Reference" in reason
    assert "secret-column-name" not in reason


def test_a_database_rule_failure_names_the_rule_not_the_sql(su, workers, monkeypatch) -> None:
    """The pre-fix bug, forced: the progress check itself rejecting the update."""
    w = activated(su, members=3, excluded=set())
    monkeypatch.setattr(
        CampaignWorkerRepository, "count_accepted_members_through", lambda self, **k: 99
    )
    workers.enroll_activation_chunk.apply(kwargs=own_kwargs(su, w)).get()
    job = own_job(su, w, "ENROLL")
    assert job["state"] == "FAILED"
    assert "campaign_planning_jobs_progress_check" in job["error_reason"]
    assert "UPDATE" not in job["error_reason"]


# ---------------------------------------------------------------------------
# Retry preparation (API) and the stuck-planning alert
# ---------------------------------------------------------------------------


def test_retry_preparation_reports_and_retries_every_failed_job(
    session_factory, su, producer, workers
) -> None:
    w = activated(su, members=4, excluded={1})
    su.execute("SET session_replication_role = replica")
    su.execute(
        "UPDATE public.campaign_planning_jobs SET state='FAILED', error_reason='Database busy, retried 3 times' "
        "WHERE campaign_id=%s AND phase='ENROLL'",
        [w.campaign_id],
    )
    su.execute("SET session_replication_role = origin")

    session, ctx = api(session_factory, w)
    try:
        shown = CampaignActivationService(session).get_planning_status(ctx, w.campaign_id)
        assert shown.failed_jobs == 1
        assert shown.enroll.error_reason == "Database busy, retried 3 times"
        producer.sent.clear()
        CampaignActivationService(session).retry_planning(ctx, w.campaign_id)
    finally:
        session.close()
    retry = [k for n, k, _ in producer.sent if n == "campaigns.retry_planning_job"]
    assert len(retry) == 1

    workers.sent.clear()
    workers.retry_planning_job.apply(kwargs=retry[0]).get()
    plan(workers, su, w)
    assert_fully_planned(su, w, 3)

    session, ctx = api(session_factory, w, "MEMBER")
    try:
        with pytest.raises(AppError) as info:
            CampaignActivationService(session).retry_planning(ctx, w.campaign_id)
        assert info.value.status_code == 403
    finally:
        session.close()


def _attention(session_factory):
    session = session_factory()
    try:
        return SchedulerRepository(session).find_planning_jobs_needing_attention()
    finally:
        session.rollback()
        session.close()


def test_stuck_alert_flags_failed_and_stale_jobs_and_notifies_managers_once(
    session_factory, su, workers
) -> None:
    w = activated(su, members=3, excluded=set())
    su.execute("SET session_replication_role = replica")
    su.execute(
        "UPDATE public.campaign_planning_jobs SET state='FAILED', error_reason='boom' "
        "WHERE campaign_id=%s AND phase='ENROLL'",
        [w.campaign_id],
    )
    su.execute("SET session_replication_role = origin")

    found = [j for j in _attention(session_factory) if j["campaign_id"] == w.campaign_id]
    # The RENDER waits on the failed ENROLL: only the ENROLL is reported.
    assert [(j["phase"], j["state"]) for j in found] == [("ENROLL", "FAILED")]

    kwargs = {"workspace_id": str(w.ws), "campaign_id": str(w.campaign_id), "job_id": str(found[0]["job_id"])}
    workers.notify_planning_stuck.apply(kwargs=kwargs).get()
    workers.notify_planning_stuck.apply(kwargs=kwargs).get()  # repeat: no second notification
    rows = su.execute(
        "SELECT recipient_user_id, type, resource_link FROM public.notifications WHERE workspace_id=%s",
        [w.ws],
    ).fetchall()
    assert {r[0] for r in rows} == {w.owner, w.manager}  # MANAGER+ only, once each
    assert {r[1] for r in rows} == {"campaign.planning_stuck"}
    assert rows[0][2] == f"/app/campaigns/{w.campaign_id}/overview"


def test_stuck_alert_ignores_abandoned_captures_healthy_and_old_jobs(session_factory, su) -> None:
    w = activated(su, members=2, excluded=set())
    su.execute("SET session_replication_role = replica")
    # ENROLL untouched for 20 minutes with no lease: stuck. RENDER waits on it.
    su.execute(
        "UPDATE public.campaign_planning_jobs SET updated_at = now() - interval '20 minutes' "
        "WHERE campaign_id=%s AND phase='ENROLL'",
        [w.campaign_id],
    )
    su.execute(
        "UPDATE public.campaign_audiences SET status='ABANDONED' WHERE id=%s", [w.audience_id]
    )
    _insert(
        su, "campaign_planning_jobs", workspace_id=w.ws, campaign_id=w.campaign_id,
        audience_id=w.audience_id, phase="CAPTURE", state="FAILED", error_reason="abandoned_by_user",
        total_count=2,
    )
    su.execute("SET session_replication_role = origin")
    found = [j for j in _attention(session_factory) if j["campaign_id"] == w.campaign_id]
    assert [(j["phase"], j["state"]) for j in found] == [("ENROLL", "PENDING")]

    su.execute("SET session_replication_role = replica")
    su.execute(
        "UPDATE public.campaign_planning_jobs SET updated_at = now() - interval '3 days' WHERE campaign_id=%s",
        [w.campaign_id],
    )
    su.execute("SET session_replication_role = origin")
    assert not [j for j in _attention(session_factory) if j["campaign_id"] == w.campaign_id]


def test_stuck_alert_lists_a_new_failure_behind_many_older_ones(session_factory, su) -> None:
    """F3: no cap ordered oldest first, so a newer failure is never starved."""
    w = activated(su, members=1, excluded=set())
    su.execute("SET session_replication_role = replica")  # filler audiences need no rows
    for _ in range(60):
        _insert(
            su, "campaign_planning_jobs", workspace_id=w.ws, campaign_id=w.campaign_id,
            audience_id=uuid.uuid4(), phase="CAPTURE", state="FAILED", error_reason="old",
            total_count=1, updated_at=datetime.now(UTC) - timedelta(hours=2),
        )
    su.execute(
        "UPDATE public.campaign_planning_jobs SET state='FAILED', error_reason='new' "
        "WHERE campaign_id=%s AND phase='ENROLL'",
        [w.campaign_id],
    )
    su.execute("SET session_replication_role = origin")
    found = [j for j in _attention(session_factory) if j["campaign_id"] == w.campaign_id]
    assert len(found) == 61
    assert ("ENROLL", "FAILED") in {(j["phase"], j["state"]) for j in found}
