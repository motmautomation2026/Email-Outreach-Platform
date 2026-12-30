# ruff: noqa: E501
"""I-90 step 2: apply the reviewed dry-run decisions to UNKNOWN_OUTCOME messages.

--dry-run (the default) does every read, check and slot placement, reports what
it would do, and rolls back. --apply commits, one transaction per batch.

Inputs
  --csv   the reviewed CSV from i90_unknown_outcome_dry_run.py. GMAIL rows act on
          their `decision`: MARK_SENT or RETRY. Anything else is left as it is.
  --smtp-decisions  optional `message_id,decision` file (decision SENT or RETRY)
          for non-Gmail rows, after the mailbox owners checked their Sent folders.
          A non-Gmail row not listed stays UNKNOWN_OUTCOME. A bad file (unknown id,
          a Gmail id, any other decision, a duplicate) is refused before anything runs.

Per message, under row locks (attempt, then message: the order recovery and the
send finalize use), it first re-checks that nothing changed since the dry run: the
message is still UNKNOWN_OUTCOME, the CSV's attempt is still its UNKNOWN attempt,
the mailbox provider and the late provider evidence are unchanged. Otherwise it
is skipped and reported. Every write is guarded by status and the version read.

  MARK_SENT  attempt -> ACCEPTED (Gmail id, thread id, Message-ID); message -> SENT
             at the real sent time, so follow-ups count from it; audit
             message.reconciled_accepted (as ReconciliationService).
  SMTP SENT  the same, without Gmail ids; sent time = the authorization time.
  RETRY      attempt -> NOT_INVOKED (not in Sent); message -> SCHEDULED as a fresh
             send, placed by the campaign ReplanPlanner (per-mailbox daily cap and
             spacing, campaign daily limit, sending window; the remainder carries to
             later days); audit message.reconciled_not_sent. The send gates re-check
             eligibility (unsubscribed, replied, campaign RUNNING, mailbox
             CONNECTED) when it is sent. Skipped if the campaign is not RUNNING.

Run inside a worker container:
  python /tmp/i90_apply.py --csv /tmp/i90.csv [--smtp-decisions /tmp/smtp.csv] [--apply]
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session

CSV_COLUMNS = [
    "message_id",
    "workspace_id",
    "mailbox_id",
    "mailbox_address",
    "provider",
    "lead_id",
    "attempt_id",
    "authorized_at",
    "attempt_error_code",
    "late_evidence",
    "match_count",
    "gmail_message_id",
    "gmail_thread_id",
    "sent_message_id_header",
    "sent_at",
    "decision",
    "reason",
]
AUTHORIZATION_WINDOW = timedelta(
    seconds=30
)  # sending.service.AUTHORIZATION_WINDOW_SECONDS
SOURCE = "i90_reconciliation"


@dataclass
class Item:
    message_id: UUID
    workspace_id: UUID
    attempt_id: UUID
    provider: str
    late_evidence: str
    action: str  # MARK_SENT | SMTP_SENT | RETRY
    gmail_message_id: str | None = None
    gmail_thread_id: str | None = None
    sent_message_id_header: str | None = None
    sent_at: datetime | None = None


@dataclass
class Result:
    message_id: UUID
    action: str  # what was (or would be) done, or SKIPPED
    reason: str = ""
    due_at: datetime | None = None


@dataclass
class Summary:
    results: list[Result] = field(default_factory=list)

    @property
    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for r in self.results:
            out[r.action] = out.get(r.action, 0) + 1
        return out


class _Skip(Exception):
    pass


def _evidence_set(value: str | None) -> frozenset[str]:
    return frozenset(filter(None, (value or "").split(",")))


def read_items(csv_path: str, smtp_path: str | None) -> tuple[list[Item], list[str]]:
    """Actionable items and notes for rows left alone. Raises ValueError on any
    problem in the decisions file, so a bad file never half-applies."""
    with open(csv_path, newline="", encoding="utf-8") as fh:
        rows = {UUID(r["message_id"]): r for r in csv.DictReader(fh)}

    smtp: dict[UUID, str] = {}
    if smtp_path:
        with open(smtp_path, newline="", encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                mid = UUID(r["message_id"].strip())
                decision = r["decision"].strip().upper()
                if decision not in ("SENT", "RETRY"):
                    raise ValueError(
                        f"{mid}: decision must be SENT or RETRY, got {decision!r}"
                    )
                if mid in smtp:
                    raise ValueError(f"{mid}: listed twice")
                if mid not in rows:
                    raise ValueError(f"{mid}: not in the reviewed CSV")
                if rows[mid]["provider"] == "GMAIL":
                    raise ValueError(
                        f"{mid}: a GMAIL row; its decision comes from the CSV"
                    )
                smtp[mid] = decision

    items: list[Item] = []
    notes: list[str] = []
    for mid, r in rows.items():
        base: dict[str, Any] = dict(
            message_id=mid,
            workspace_id=UUID(r["workspace_id"]),
            attempt_id=UUID(r["attempt_id"]),
            provider=r["provider"],
            late_evidence=r["late_evidence"],
        )
        if r["provider"] != "GMAIL":
            decision = smtp.get(mid)
            if decision is None:
                notes.append(
                    f"{mid}: {r['provider']} not in the decisions file, stays UNKNOWN_OUTCOME"
                )
            else:
                items.append(
                    Item(**base, action="SMTP_SENT" if decision == "SENT" else "RETRY")
                )
            continue
        if r["decision"] == "RETRY":
            items.append(Item(**base, action="RETRY"))
        elif r["decision"] == "MARK_SENT":
            if not (r["gmail_message_id"] and r["sent_at"]):
                raise ValueError(f"{mid}: MARK_SENT without gmail_message_id/sent_at")
            items.append(
                Item(
                    **base,
                    action="MARK_SENT",
                    gmail_message_id=r["gmail_message_id"],
                    gmail_thread_id=r["gmail_thread_id"] or None,
                    sent_message_id_header=r["sent_message_id_header"] or None,
                    sent_at=datetime.fromisoformat(r["sent_at"]),
                )
            )
        else:
            notes.append(
                f"{mid}: decision {r['decision']} is not actionable, left alone"
            )
    return items, notes


class _Applier:
    def __init__(
        self,
        session: Session,
        default_pacing: Any,
        now: datetime,
        planners: dict[UUID, Any],
    ) -> None:
        from app.modules.campaigns.worker_repository import CampaignWorkerRepository
        from app.modules.sending.repository import SendingRepository

        self.session = session
        self.campaigns = CampaignWorkerRepository(session)
        self.sending = SendingRepository(session)
        self.default_pacing = default_pacing
        self.now = now
        # One planner per campaign for the whole run: it remembers the slots it
        # gave out, also in a dry run where earlier batches are rolled back.
        self.planners = planners

    def _as_sender(self, ws: UUID) -> None:
        from app.db.context import set_transaction_context
        from app.modules.sending.repository import _safe_set_role

        _safe_set_role(self.session, "app_worker_send")
        set_transaction_context(self.session, workspace_id=ws)

    def process(self, item: Item) -> Result:
        ws = item.workspace_id
        self._as_sender(ws)
        p = {"ws": str(ws), "mid": str(item.message_id), "aid": str(item.attempt_id)}
        attempt = (
            self.session.execute(
                text(
                    "SELECT message_id, evidence_state, authorization_deadline "
                    "FROM public.message_attempts WHERE workspace_id = :ws AND id = :aid FOR UPDATE"
                ),
                p,
            )
            .mappings()
            .first()
        )
        msg = (
            self.session.execute(
                text(
                    """
                SELECT m.status, m.version, m.campaign_id, m.mailbox_id,
                       m.schedule_generation, mb.provider
                FROM public.messages m
                JOIN public.mailboxes mb
                  ON mb.workspace_id = m.workspace_id AND mb.id = m.mailbox_id
                WHERE m.workspace_id = :ws AND m.id = :mid
                FOR UPDATE OF m
                """
                ),
                p,
            )
            .mappings()
            .first()
        )
        late = self.session.execute(
            text(
                "SELECT string_agg(DISTINCT classification, ',') FROM public.attempt_evidence "
                "WHERE workspace_id = :ws AND attempt_id = :aid AND source_kind = 'late_provider_result'"
            ),
            p,
        ).scalar()
        if msg is None or attempt is None:
            raise _Skip("changed_since_dry_run:not_found")
        if msg["status"] != "UNKNOWN_OUTCOME":
            raise _Skip(f"changed_since_dry_run:status={msg['status']}")
        if (
            str(attempt["message_id"]) != str(item.message_id)
            or attempt["evidence_state"] != "UNKNOWN"
        ):
            raise _Skip("changed_since_dry_run:attempt")
        if msg["provider"] != item.provider:
            raise _Skip("changed_since_dry_run:provider")
        if _evidence_set(late) != _evidence_set(item.late_evidence):
            raise _Skip(f"changed_since_dry_run:late_evidence={late or ''}")

        version = int(msg["version"])
        if item.action in ("MARK_SENT", "SMTP_SENT"):
            sent_at = item.sent_at or (
                attempt["authorization_deadline"] - AUTHORIZATION_WINDOW
            )
            self._mark_sent(item, version, sent_at)
            return Result(item.message_id, item.action)
        due, generation = self._place(item, msg)
        self._schedule(item, version, due, generation)
        return Result(item.message_id, "RETRY", due_at=due)

    def _mark_sent(self, item: Item, version: int, sent_at: datetime) -> None:
        ws = item.workspace_id
        meta = {
            "reconciled_at": self.now.isoformat(),
            "result": "accepted",
            "source": SOURCE,
            "evidence": "gmail_sent_folder"
            if item.action == "MARK_SENT"
            else "owner_checked_sent_folder",
            "provider_message_id": item.gmail_message_id,
            # The provider's own time stays on the message (accepted_at); the
            # attempt cannot complete before it started (CHECK), clock skew aside.
            "provider_sent_at": sent_at.isoformat(),
            "completed_at_rule": "greatest(provider_sent_at, started_at)",
        }
        self._as_sender(ws)
        self.session.execute(
            text(
                """
                UPDATE public.message_attempts
                SET evidence_state = 'ACCEPTED',
                    completed_at = GREATEST(CAST(:sent_at AS timestamptz), started_at),
                    provider_message_ref = :gid, provider_thread_ref = :tid,
                    provider_request_id = :rfc, reconciliation_metadata = CAST(:meta AS jsonb)
                WHERE workspace_id = :ws AND id = :aid AND evidence_state = 'UNKNOWN'
                """
            ),
            {
                "ws": str(ws),
                "aid": str(item.attempt_id),
                "sent_at": sent_at,
                "gid": item.gmail_message_id,
                "tid": item.gmail_thread_id,
                "rfc": item.sent_message_id_header,
                "meta": json.dumps(meta),
            },
        )
        updated = cast(
            CursorResult[Any],
            self.session.execute(
                text(
                    """
                UPDATE public.messages
                SET status = 'SENT', accepted_at = :sent_at,
                    provider_message_id = COALESCE(:gid, provider_message_id),
                    rfc_message_id = COALESCE(rfc_message_id, :rfc),
                    hold_reason = NULL, version = version + 1
                WHERE workspace_id = :ws AND id = :mid
                  AND status = 'UNKNOWN_OUTCOME' AND version = :v
                """
                ),
                {
                    "ws": str(ws),
                    "mid": str(item.message_id),
                    "sent_at": sent_at,
                    "gid": item.gmail_message_id,
                    "rfc": item.sent_message_id_header,
                    "v": version,
                },
            ),
        ).rowcount
        if updated != 1:
            raise _Skip("changed_since_dry_run:version")
        self.sending.record_audit_event(
            workspace_id=ws,
            action="message.reconciled_accepted",
            target_id=item.message_id,
            after_state={
                "status": "SENT",
                "provider_message_id": item.gmail_message_id,
            },
            reason=SOURCE,
        )

    def _place(self, item: Item, msg: Any) -> tuple[datetime, int]:
        from app.db.context import set_transaction_context
        from app.modules.campaigns.pacing import ReplanPlanner
        from app.modules.campaigns.scheduling import WindowCalendar, project_into_window

        ws, campaign_id = item.workspace_id, UUID(str(msg["campaign_id"]))
        set_transaction_context(self.session, workspace_id=ws)
        generation = self.session.execute(
            text(
                "SELECT schedule_generation FROM public.campaigns WHERE workspace_id = :ws AND id = :c"
            ),
            {"ws": str(ws), "c": str(campaign_id)},
        ).scalar()
        ctx = self.campaigns.get_reconcile_context(
            workspace_id=ws, campaign_id=campaign_id, generation=int(generation or 0)
        )
        if ctx is None:
            raise _Skip("campaign_not_running")
        # A message that went UNKNOWN_OUTCOME before a pause/resume keeps the older
        # generation (the post-resume reconcile never re-stamps UNKNOWN_OUTCOME). It
        # is re-placed here under the current settings, so it takes the current
        # generation, as the reconcile pass does for overdue work.
        # Serialise with progression/reconcile, which read the same free slots.
        self.campaigns.lock_campaign_for_planning(
            workspace_id=ws, campaign_id=campaign_id
        )
        planner = self.planners.get(campaign_id)
        if planner is None:
            mailbox_ids = [
                UUID(str(r["mailbox_id"]))
                for r in self.campaigns.list_eligible_campaign_mailboxes(
                    workspace_id=ws, campaign_id=campaign_id
                )
            ]
            policies = self.campaigns.list_mailbox_limit_policies(
                workspace_id=ws, mailbox_ids=mailbox_ids
            )
            window = {
                "timezone": ctx["timezone"],
                "weekday_set": int(ctx["weekday_set"]),
                "window_start_local": ctx["window_start_local"],
                "window_end_local": ctx["window_end_local"],
            }
            planner = ReplanPlanner(
                WindowCalendar(self.now, **window),
                project=lambda at: project_into_window(at, **window),
                mailbox_count=len(mailbox_ids),
                campaign_daily_limit=ctx["daily_limit"],
                policies=policies,
                default=self.default_pacing,
                recipients=self.campaigns.max_recipients_per_email(
                    workspace_id=ws, campaign_id=campaign_id
                ),
                emails=self.campaigns.list_mailbox_emails(
                    workspace_id=ws,
                    campaign_id=campaign_id,
                    mailbox_ids=mailbox_ids,
                    generation=int(ctx["schedule_generation"]),
                    keeps_times=False,
                    now=self.now,
                ),
                campaign_id=campaign_id,
                timezone=self.campaigns.workspace_timezone(workspace_id=ws),
            )
            self.planners[campaign_id] = planner
        due: datetime = planner.place(
            UUID(str(msg["mailbox_id"])),
            earliest=self.now,
            message_id=item.message_id,
        )
        return max(due, self.now), int(ctx["schedule_generation"])

    def _schedule(
        self, item: Item, version: int, due: datetime, generation: int
    ) -> None:
        ws = item.workspace_id
        meta = {
            "reconciled_at": self.now.isoformat(),
            "result": "not_sent",
            "completed_at_rule": "greatest(reconciled_at, started_at)",
            "source": SOURCE,
            "evidence": "not_in_gmail_sent_folder"
            if item.provider == "GMAIL"
            else "owner_checked_sent_folder",
        }
        self._as_sender(ws)
        self.session.execute(
            text(
                """
                UPDATE public.message_attempts
                SET evidence_state = 'NOT_INVOKED',
                    completed_at = GREATEST(CAST(:now AS timestamptz), started_at),
                    reconciliation_metadata = CAST(:meta AS jsonb)
                WHERE workspace_id = :ws AND id = :aid AND evidence_state = 'UNKNOWN'
                """
            ),
            {
                "ws": str(ws),
                "aid": str(item.attempt_id),
                "now": self.now,
                "meta": json.dumps(meta),
            },
        )
        updated = cast(
            CursorResult[Any],
            self.session.execute(
                text(
                    """
                UPDATE public.messages
                SET status = 'SCHEDULED', due_at = :due, dispatch_origin = NULL,
                    claim_expires_at = NULL, dispatch_generation = dispatch_generation + 1,
                    hold_reason = NULL, version = version + 1
                WHERE workspace_id = :ws AND id = :mid
                  AND status = 'UNKNOWN_OUTCOME' AND version = :v
                """
                ),
                {"ws": str(ws), "mid": str(item.message_id), "due": due, "v": version},
            ),
        ).rowcount
        if updated != 1:
            raise _Skip("changed_since_dry_run:version")
        from app.modules.sending.repository import _safe_set_role

        # schedule_generation belongs to app_worker_general (as in reconcile).
        _safe_set_role(self.session, "app_worker_general")
        self.session.execute(
            text(
                "UPDATE public.messages SET schedule_generation = :gen "
                "WHERE workspace_id = :ws AND id = :mid AND status = 'SCHEDULED'"
            ),
            {"ws": str(ws), "mid": str(item.message_id), "gen": generation},
        )
        self.sending.record_audit_event(
            workspace_id=ws,
            action="message.reconciled_not_sent",
            target_id=item.message_id,
            after_state={"status": "SCHEDULED", "due_at": due.isoformat()},
            reason=SOURCE,
        )


def run(
    session_factory: Callable[[], Session],
    items: list[Item],
    *,
    apply: bool,
    batch_size: int,
    default_pacing: Any,
    now: datetime | None = None,
) -> Summary:
    now = now or datetime.now(UTC)
    summary = Summary()
    planners: dict[UUID, Any] = {}
    for start in range(0, len(items), batch_size):
        session = session_factory()
        applier = _Applier(session, default_pacing, now, planners)
        try:
            for item in items[start : start + batch_size]:
                savepoint = session.begin_nested()
                try:
                    summary.results.append(applier.process(item))
                    savepoint.commit()
                except _Skip as skip:
                    savepoint.rollback()
                    summary.results.append(
                        Result(item.message_id, "SKIPPED", str(skip))
                    )
                except Exception as exc:  # report it, keep the rest of the batch
                    savepoint.rollback()
                    summary.results.append(
                        Result(
                            item.message_id,
                            "SKIPPED",
                            f"error:{type(exc).__name__}:{str(exc)[:160]}",
                        )
                    )
            if apply:
                session.commit()
            else:
                session.rollback()
        finally:
            session.close()
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--csv", required=True)
    parser.add_argument("--smtp-decisions")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", default=True)
    mode.add_argument("--apply", action="store_true")
    parser.add_argument("--batch-size", type=int, default=10)
    args = parser.parse_args(argv)

    from app.core.config import Settings
    from app.db.session import make_session_factory
    from app.modules.campaigns.pacing import MailboxPacing

    settings = Settings.current()
    try:
        items, notes = read_items(args.csv, args.smtp_decisions)
    except ValueError as exc:
        print(f"Refused: {exc}", file=sys.stderr)
        return 2
    summary = run(
        make_session_factory(settings),
        items,
        apply=args.apply,
        batch_size=max(1, args.batch_size),
        default_pacing=MailboxPacing(
            daily_cap=settings.mailbox_default_daily_cap,
            min_spacing_seconds=settings.mailbox_default_min_spacing_seconds,
        ),
    )
    for note in notes:
        print(f"LEFT   {note}")
    for r in summary.results:
        due = f" due_at={r.due_at.isoformat()}" if r.due_at else ""
        print(f"{r.action:<10} {r.message_id}{due} {r.reason}".rstrip())
    print(
        f"\n{'APPLIED' if args.apply else 'DRY RUN (nothing changed)'}: "
        + ", ".join(f"{k}={v}" for k, v in sorted(summary.counts.items()))
        + f"; left alone={len(notes)}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
