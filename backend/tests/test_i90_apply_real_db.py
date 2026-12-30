"""I-90 apply script (backend/scripts/i90_apply_reconciliation.py) against a REAL
PostgreSQL (pgserver): real roles, RLS, guard triggers and CHECKs.

UNKNOWN_OUTCOME rows are made the way production got them: an expired PREPARED
attempt swept by RecoveryService. No provider is called and no email is sent."""

# ruff: noqa: E402, E501, F811
from __future__ import annotations

import csv
import importlib.util
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

pytest.importorskip("pgserver")

from app.modules.campaigns.pacing import MailboxPacing
from app.modules.sending.recovery_service import RecoveryService
from tests.support.pause_support import (
    add_message,
    discoverable,
    force_status,
    today_at,
    world,
)
from tests.test_late_provider_result_real_db import (  # noqa: F401
    RETRYABLE,
    finalize,
    session_factory,
    su,
    uri,
)
from tests.test_same_thread_real_db import replica

_PATH = Path(__file__).resolve().parents[1] / "scripts" / "i90_apply_reconciliation.py"
_spec = importlib.util.spec_from_file_location("i90_apply", _PATH)
assert _spec and _spec.loader
apply_mod = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = apply_mod
_spec.loader.exec_module(apply_mod)

NOW = today_at(10)  # inside the seed window (09:00-17:00 UTC, every day)
PACING = MailboxPacing(daily_cap=50, min_spacing_seconds=60)


def unknown(su, w, i: int, *, started_at: datetime | None = None, due_at: datetime | None = None) -> tuple[uuid.UUID, uuid.UUID]:
    """A message left UNKNOWN_OUTCOME by the recovery sweep (as in production)."""
    now = datetime.now(UTC)
    started = started_at or now - timedelta(minutes=5)
    message = add_message(su, w, i, status="SENDING", due_at=due_at or now - timedelta(minutes=5))
    attempt = uuid.uuid4()
    replica(
        su,
        """INSERT INTO public.message_attempts
           (id, workspace_id, message_id, mailbox_id, ordinal, invocation_owner, credential_generation,
            authorization_deadline, dispatch_generation, evidence_state, started_at)
           VALUES (%s,%s,%s,%s,1,'worker-send:t',1,%s,1,'PREPARED',%s)""",
        [attempt, w.ws, message, w.mailbox_id, started + timedelta(seconds=25), started],
    )
    return message, attempt


def recover_all(session_factory, w) -> None:
    session = session_factory()
    try:
        RecoveryService(session).recover_stale_executions(workspace_id=w.ws, now=datetime.now(UTC))
    finally:
        session.close()


def gmail(su, w) -> None:
    replica(su, "UPDATE public.mailboxes SET provider='GMAIL' WHERE id=%s", [w.mailbox_id])


def csv_row(w, message, attempt, decision: str, provider: str = "GMAIL", **extra) -> dict:
    row = {c: "" for c in apply_mod.CSV_COLUMNS}
    row.update(
        message_id=str(message), workspace_id=str(w.ws), mailbox_id=str(w.mailbox_id),
        provider=provider, attempt_id=str(attempt), late_evidence="", decision=decision,
    )
    row.update({k: str(v) for k, v in extra.items()})
    return row


def write(tmp_path, rows: list[dict], smtp: list[tuple] | None = None) -> tuple[str, str | None]:
    path = tmp_path / "reviewed.csv"
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=apply_mod.CSV_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    smtp_path = None
    if smtp is not None:
        smtp_path = tmp_path / "smtp.csv"
        with open(smtp_path, "w", newline="", encoding="utf-8") as fh:
            fh.write("message_id,decision\n")
            for mid, decision in smtp:
                fh.write(f"{mid},{decision}\n")
    return str(path), (str(smtp_path) if smtp_path else None)


def run(session_factory, tmp_path, rows, smtp=None, *, apply: bool, batch_size: int = 10, pacing=PACING):
    csv_path, smtp_path = write(tmp_path, rows, smtp)
    items, notes = apply_mod.read_items(csv_path, smtp_path)
    summary = apply_mod.run(session_factory, items, apply=apply, batch_size=batch_size, default_pacing=pacing, now=NOW)
    return summary, notes


def row_state(su, message) -> dict:
    cur = su.execute(
        """SELECT m.status, m.version, m.accepted_at, m.provider_message_id, m.rfc_message_id,
                  m.due_at, m.dispatch_origin, m.dispatch_generation, a.evidence_state,
                  a.provider_thread_ref, a.provider_request_id
           FROM public.messages m JOIN public.message_attempts a ON a.message_id = m.id
           WHERE m.id=%s ORDER BY a.ordinal DESC LIMIT 1""",
        [message],
    )
    return dict(zip([d.name for d in cur.description], cur.fetchone(), strict=True))


def audits(su, message, action: str) -> int:
    return su.execute(
        "SELECT count(*) FROM public.audit_events WHERE target_id=%s AND action=%s", [message, action]
    ).fetchone()[0]


SENT_AT = datetime.now(UTC) - timedelta(minutes=4, seconds=10)


def sent_extra(tag: str) -> dict:
    return dict(
        gmail_message_id=f"g-{tag}", gmail_thread_id=f"th-{tag}",
        sent_message_id_header=f"<{tag}@mail.gmail.com>", sent_at=SENT_AT.isoformat(), match_count=1,
    )


def test_dry_run_is_the_default_and_changes_nothing(session_factory, su, tmp_path) -> None:
    w = world(su)
    gmail(su, w)
    m1, a1 = unknown(su, w, 0)
    m2, a2 = unknown(su, w, 1)
    recover_all(session_factory, w)
    before = (row_state(su, m1), row_state(su, m2))

    summary, _ = run(session_factory, tmp_path, [
        csv_row(w, m1, a1, "MARK_SENT", **sent_extra("a")), csv_row(w, m2, a2, "RETRY"),
    ], apply=False)

    assert summary.counts == {"MARK_SENT": 1, "RETRY": 1}
    assert (row_state(su, m1), row_state(su, m2)) == before


def test_mark_sent_applies_the_gmail_evidence_and_audits(session_factory, su, tmp_path) -> None:
    w = world(su)
    gmail(su, w)
    m, a = unknown(su, w, 0)
    recover_all(session_factory, w)

    summary, _ = run(session_factory, tmp_path, [csv_row(w, m, a, "MARK_SENT", **sent_extra("b"))], apply=True)

    s = row_state(su, m)
    assert summary.counts == {"MARK_SENT": 1}
    assert s["status"] == "SENT" and s["evidence_state"] == "ACCEPTED"
    assert abs((s["accepted_at"] - SENT_AT).total_seconds()) < 1  # real sent time: follow-ups count from it
    assert s["provider_message_id"] == "g-b" and s["rfc_message_id"] == "<b@mail.gmail.com>"
    assert s["provider_thread_ref"] == "th-b" and s["provider_request_id"] == "<b@mail.gmail.com>"
    assert audits(su, m, "message.reconciled_accepted") == 1


def test_retry_returns_to_the_queue_spread_under_spacing_and_cap(session_factory, su, tmp_path) -> None:
    w = world(su)
    gmail(su, w)
    rows, ids = [], []
    for i in range(3):
        # Days old, as in production: an uncertain email of today counts in today's limit.
        m, a = unknown(su, w, i, due_at=NOW - timedelta(days=3))
        rows.append(csv_row(w, m, a, "RETRY"))
        ids.append(m)
    recover_all(session_factory, w)
    gen_before = row_state(su, ids[0])["dispatch_generation"]

    # A cap of 2/day: the third carries over to the next day's window. Batches of 1
    # prove placements are remembered across batches.
    summary, _ = run(session_factory, tmp_path, rows, apply=True, batch_size=1,
                     pacing=MailboxPacing(daily_cap=2, min_spacing_seconds=60))

    assert summary.counts == {"RETRY": 3}
    states = [row_state(su, m) for m in ids]
    assert all(s["status"] == "SCHEDULED" and s["evidence_state"] == "NOT_INVOKED" for s in states)
    assert all(s["dispatch_origin"] is None and s["dispatch_generation"] == gen_before + 1 for s in states)
    due = sorted(s["due_at"] for s in states)
    assert due[0] >= NOW and (due[1] - due[0]).total_seconds() >= 60
    assert due[0].date() == due[1].date() == NOW.date() and due[2].date() > NOW.date()
    assert all(9 <= d.hour < 17 for d in due)
    # Back in the normal queue: the scheduler discovers each once it is due.
    assert set(ids) <= discoverable(session_factory, w, due[2] + timedelta(seconds=1))
    assert all(audits(su, m, "message.reconciled_not_sent") == 1 for m in ids)


def test_rows_changed_since_the_dry_run_are_skipped_and_reported(session_factory, su, tmp_path) -> None:
    w = world(su)
    gmail(su, w)
    m1, a1 = unknown(su, w, 0)
    m2, a2 = unknown(su, w, 1)
    recover_all(session_factory, w)
    finalize(session_factory, w, m2, a2, RETRYABLE)  # late evidence appears after the dry run
    before = (row_state(su, m1), row_state(su, m2))

    summary, _ = run(session_factory, tmp_path, [
        csv_row(w, m1, uuid.uuid4(), "RETRY"),  # a different attempt than the one now unresolved
        csv_row(w, m2, a2, "RETRY"),
    ], apply=True)

    assert summary.counts == {"SKIPPED": 2}
    reasons = {r.message_id: r.reason for r in summary.results}
    assert reasons[m1].startswith("changed_since_dry_run") and reasons[m2].startswith("changed_since_dry_run")
    assert (row_state(su, m1), row_state(su, m2)) == before


def test_smtp_rows_follow_the_owner_file_and_unlisted_stay_unknown(session_factory, su, tmp_path) -> None:
    w = world(su)  # SMTP mailbox
    ids = [unknown(su, w, i) for i in range(3)]
    recover_all(session_factory, w)
    rows = [csv_row(w, m, a, "LEAVE_UNKNOWN", provider="SMTP") for m, a in ids]

    summary, _ = run(session_factory, tmp_path, rows, smtp=[(ids[0][0], "SENT"), (ids[1][0], "RETRY")], apply=True)

    assert summary.counts == {"SMTP_SENT": 1, "RETRY": 1}
    sent, retry, untouched = (row_state(su, m) for m, _ in ids)
    assert sent["status"] == "SENT" and sent["evidence_state"] == "ACCEPTED" and sent["accepted_at"] is not None
    assert retry["status"] == "SCHEDULED"
    assert untouched["status"] == "UNKNOWN_OUTCOME" and untouched["evidence_state"] == "UNKNOWN"


def test_retry_is_not_planned_for_a_campaign_that_is_not_running(session_factory, su, tmp_path) -> None:
    w = world(su)
    gmail(su, w)
    m, a = unknown(su, w, 0)
    recover_all(session_factory, w)
    force_status(su, w, "PAUSED")

    summary, _ = run(session_factory, tmp_path, [csv_row(w, m, a, "RETRY")], apply=True)

    assert summary.counts == {"SKIPPED": 1}
    assert summary.results[0].reason == "campaign_not_running"
    assert row_state(su, m)["status"] == "UNKNOWN_OUTCOME"


def test_a_bad_decisions_file_is_refused_before_anything_runs(tmp_path) -> None:
    gid, sid = uuid.uuid4(), uuid.uuid4()
    w = type("W", (), {"ws": uuid.uuid4(), "mailbox_id": uuid.uuid4()})
    rows = [csv_row(w, gid, uuid.uuid4(), "MANUAL_REVIEW"), csv_row(w, sid, uuid.uuid4(), "LEAVE_UNKNOWN", provider="SMTP")]
    for bad in ([(gid, "SENT")], [(uuid.uuid4(), "RETRY")], [(sid, "MAYBE")], [(sid, "SENT"), (sid, "RETRY")]):
        csv_path, smtp_path = write(tmp_path, rows, smtp=bad)
        with pytest.raises(ValueError):
            apply_mod.read_items(csv_path, smtp_path)

    csv_path, _ = write(tmp_path, rows)
    items, notes = apply_mod.read_items(csv_path, None)
    assert items == []
    assert len(notes) == 2  # MANUAL_REVIEW not actionable; the SMTP row stays UNKNOWN


def attempt_times(su, attempt) -> tuple:
    return su.execute(
        "SELECT started_at, completed_at, reconciliation_metadata FROM public.message_attempts WHERE id=%s", [attempt]
    ).fetchone()


def test_a_sent_time_before_the_attempt_started_keeps_the_real_time_on_the_message(session_factory, su, tmp_path) -> None:
    # Production: Gmail internalDate a little before the attempt's started_at (clock
    # skew); completed_at >= started_at is a CHECK on terminal attempts.
    w = world(su)
    gmail(su, w)
    m, a = unknown(su, w, 0)
    recover_all(session_factory, w)
    started = attempt_times(su, a)[0]
    early = started - timedelta(seconds=2)
    extra = sent_extra("skew") | {"sent_at": early.isoformat()}

    summary, _ = run(session_factory, tmp_path, [csv_row(w, m, a, "MARK_SENT", **extra)], apply=False)
    assert summary.counts == {"MARK_SENT": 1}, summary.results  # the dry run takes the same path
    summary, _ = run(session_factory, tmp_path, [csv_row(w, m, a, "MARK_SENT", **extra)], apply=True)

    _, completed, meta = attempt_times(su, a)
    assert summary.counts == {"MARK_SENT": 1}
    assert completed == started  # greatest(sent time, started_at)
    assert abs((row_state(su, m)["accepted_at"] - early).total_seconds()) < 0.01  # the real Gmail time
    assert meta["provider_sent_at"] == early.isoformat()


def test_smtp_sent_and_retry_never_complete_before_the_attempt_started(session_factory, su, tmp_path) -> None:
    # The authorization time (deadline - 30 s) is computed just before the attempt's
    # transaction starts, so it can be a little earlier than started_at.
    w = world(su)
    started = datetime.now(UTC) - timedelta(minutes=5)
    (m1, a1), (m2, a2) = unknown(su, w, 0, started_at=started), unknown(su, w, 1, started_at=started)
    su.execute("UPDATE public.message_attempts SET authorization_deadline = started_at + interval '29 seconds' WHERE id IN (%s,%s)", [a1, a2])
    rows = [csv_row(w, m, a, "LEAVE_UNKNOWN", provider="SMTP") for m, a in ((m1, a1), (m2, a2))]
    # A run "now" earlier than started_at (worst case for RETRY's completed_at).
    csv_path, smtp_path = write(tmp_path, rows, smtp=[(m1, "SENT"), (m2, "RETRY")])
    items, _ = apply_mod.read_items(csv_path, smtp_path)
    recover_all(session_factory, w)
    summary = apply_mod.run(session_factory, items, apply=True, batch_size=10, default_pacing=PACING, now=NOW)

    assert summary.counts == {"SMTP_SENT": 1, "RETRY": 1}, summary.results
    for a in (a1, a2):
        st, completed, _ = attempt_times(su, a)
        assert completed >= st


def test_several_retries_in_one_campaign_and_mailbox_in_one_batch(session_factory, su, tmp_path) -> None:
    w = world(su)
    gmail(su, w)
    pairs = [unknown(su, w, i) for i in range(3)]
    recover_all(session_factory, w)

    summary, _ = run(session_factory, tmp_path, [csv_row(w, m, a, "RETRY") for m, a in pairs], apply=True, batch_size=10)

    assert summary.counts == {"RETRY": 3}, summary.results
    due = sorted(row_state(su, m)["due_at"] for m, _ in pairs)
    assert all((b - a).total_seconds() >= 60 for a, b in zip(due, due[1:], strict=False))


def test_retry_in_a_campaign_resumed_since_the_incident_takes_its_current_generation(session_factory, su, tmp_path) -> None:
    # Production: the campaign was paused and resumed after the message went
    # UNKNOWN_OUTCOME. The post-resume reconcile never re-stamps UNKNOWN_OUTCOME, so
    # the message keeps the older generation: that is not a change since the dry run.
    w = world(su)
    gmail(su, w)
    pairs = [unknown(su, w, i) for i in range(2)]
    recover_all(session_factory, w)
    replica(su, "UPDATE public.campaigns SET schedule_generation = schedule_generation + 1 WHERE id=%s", [w.campaign_id])
    current = su.execute("SELECT schedule_generation FROM public.campaigns WHERE id=%s", [w.campaign_id]).fetchone()[0]

    summary, _ = run(session_factory, tmp_path, [csv_row(w, m, a, "RETRY") for m, a in pairs], apply=True)

    assert summary.counts == {"RETRY": 2}, summary.results
    gens = [su.execute("SELECT schedule_generation FROM public.messages WHERE id=%s", [m]).fetchone()[0] for m, _ in pairs]
    assert gens == [current, current]
    last_due = max(row_state(su, m)["due_at"] for m, _ in pairs)
    assert {m for m, _ in pairs} <= discoverable(session_factory, w, last_due + timedelta(seconds=1))
