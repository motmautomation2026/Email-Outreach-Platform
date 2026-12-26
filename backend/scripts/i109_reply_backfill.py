# ruff: noqa: E501
"""I-109 backfill: stored replies that were never matched, and delivery notices
stored as human replies.

Per workspace, in one transaction:

1. Notices. Rows classified HUMAN_REPLY that the current rules recognize as a mail
   system's notice ("Warning: x@y - User unknown!", "Expired: <our subject>",
   mailer-daemon, no-reply and Exchange system senders) become AUTOMATED, and the REPLIED outcome they
   recorded, if any, is deleted so the lead no longer counts as replied. A sequence
   such a notice stopped is reported and NOT restarted: that would send email.
2. Replies. Every UNRESOLVED row goes through the same matching as the live sweep:
   In-Reply-To/References quoting an email of the same mailbox links it to the
   message, campaign and lead and records the reply. An enrollment is stopped, and
   its unsent messages cancelled, only if it is still ACTIVE.

--dry-run (the default) does all of it and rolls back, so the output is exact but
nothing changes. --apply commits per workspace; an interrupted run is simply started
again. The output shows senders and subjects for review: do not paste it publicly.

Deleting an outcome needs the database owner login (`postgres`, the DATABASE_URL
user); it stops with WrongRole otherwise. The live sweep runs the same matching once
the new worker-sync is up, so review the dry run BEFORE restarting it: see "Backfill
reply matching" in docs/operations/DEPLOYMENT.md.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session


class WrongRole(RuntimeError):
    pass


@dataclass(frozen=True)
class Match:
    workspace_id: UUID
    inbound_id: UUID
    campaign_id: UUID
    enrollment_id: UUID
    classification: str
    other_sender: bool
    stopped: int
    cancelled: int
    sender: str
    subject: str


@dataclass(frozen=True)
class Notice:
    workspace_id: UUID
    inbound_id: UUID
    outcomes_removed: int
    enrollment_stopped: bool
    sender: str
    subject: str


@dataclass
class Report:
    matched: list[Match] = field(default_factory=list)
    notices: list[Notice] = field(default_factory=list)
    still_unresolved: int = 0


def check_role(session: Session) -> None:
    if not session.execute(
        text(
            "SELECT (r.rolsuper OR r.rolbypassrls) "
            "AND has_table_privilege('public.recipient_outcomes', 'DELETE') "
            "AND has_table_privilege('public.platform_audit_events', 'INSERT') "
            "FROM pg_catalog.pg_roles r WHERE r.rolname = current_user"
        )
    ).scalar():
        raise WrongRole(
            "connect as the database owner (postgres): this login cannot delete "
            "outcomes, or row-level security would hide them"
        )


def _fix_notices(session: Session, ws: UUID, report: Report) -> None:
    from app.modules.replies.dsn import is_delivery_notice
    from app.modules.replies.repository import ReplyRepository

    session.execute(text("RESET ROLE"))
    rows = session.execute(
        text(
            "SELECT id, COALESCE(participants->'from'->>'address', '') AS sender, "
            "COALESCE(subject, '') AS subject, in_reply_to FROM public.inbound_messages "
            "WHERE workspace_id = :ws AND COALESCE(classification, 'HUMAN_REPLY') = 'HUMAN_REPLY' "
            "ORDER BY received_at"
        ),
        {"ws": ws},
    ).all()
    for row in rows:
        if not is_delivery_notice(
            from_address=row.sender, subject=row.subject, in_reply_to=row.in_reply_to
        ):
            continue
        ReplyRepository(session).mark_inbound_message_automated(
            workspace_id=ws, inbound_message_id=row.id
        )
        session.execute(text("RESET ROLE"))
        ids = {"ws": ws, "id": row.id}
        # Stopped by this notice alone: no other message recorded a reply.
        stopped = session.execute(
            text(
                "SELECT EXISTS (SELECT 1 FROM public.recipient_outcomes o "
                "JOIN public.campaign_enrollments e ON e.workspace_id = o.workspace_id AND e.id = o.enrollment_id "
                "WHERE o.workspace_id = :ws AND o.inbound_message_id = :id AND o.kind = 'REPLIED' "
                "AND e.state = 'STOPPED' AND e.stop_reason = 'REPLIED' "
                "AND NOT EXISTS (SELECT 1 FROM public.recipient_outcomes o2 "
                "WHERE o2.workspace_id = o.workspace_id AND o2.enrollment_id = o.enrollment_id "
                "AND o2.kind = 'REPLIED' AND o2.id <> o.id))"
            ),
            ids,
        ).scalar()
        removed = session.execute(
            text(
                "DELETE FROM public.recipient_outcomes "
                "WHERE workspace_id = :ws AND inbound_message_id = :id AND kind = 'REPLIED'"
            ),
            ids,
        ).rowcount  # type: ignore[attr-defined]
        report.notices.append(
            Notice(ws, row.id, removed, bool(stopped), row.sender, row.subject)
        )


def _match_replies(session: Session, ws: UUID, report: Report) -> None:
    from app.modules.replies.schemas import ReplyEvidenceType
    from app.modules.replies.service import ReplySyncService

    session.execute(text("RESET ROLE"))
    mailboxes = session.execute(
        text(
            "SELECT DISTINCT mailbox_id FROM public.inbound_messages "
            "WHERE workspace_id = :ws AND association_status = 'UNRESOLVED' ORDER BY 1"
        ),
        {"ws": ws},
    ).scalars().all()
    service = ReplySyncService(session)
    for mailbox_id in mailboxes:
        rows = service.repository.find_unresolved_inbound_messages(
            workspace_id=ws, mailbox_id=mailbox_id, limit=1_000_000
        )
        for row in rows:
            result = service.reconcile_inbound_message(
                workspace_id=ws, mailbox_id=mailbox_id, row=row
            )
            if result is None:
                report.still_unresolved += 1
                continue
            match, stopped, cancelled = result
            report.matched.append(
                Match(
                    workspace_id=ws,
                    inbound_id=row["id"],
                    campaign_id=match.campaign_id,
                    enrollment_id=match.enrollment_id,
                    classification=row["classification"] or "HUMAN_REPLY",
                    other_sender=match.evidence_type
                    == ReplyEvidenceType.RFC_HEADER_OTHER_SENDER.value,
                    stopped=stopped,
                    cancelled=cancelled,
                    sender=((row["participants"] or {}).get("from") or {}).get("address") or "",
                    subject=row["subject"] or "",
                )
            )


def run(session_factory: Callable[[], Session], *, apply: bool) -> Report:
    report = Report()
    with session_factory() as session:
        check_role(session)
        workspaces = session.execute(
            text("SELECT DISTINCT workspace_id FROM public.inbound_messages ORDER BY 1")
        ).scalars().all()
        session.rollback()
        for ws in workspaces:
            matched, notices = len(report.matched), len(report.notices)
            _fix_notices(session, ws, report)
            _match_replies(session, ws, report)
            changed = {
                "matched": len(report.matched) - matched,
                "notices": len(report.notices) - notices,
                "outcomes_removed": sum(n.outcomes_removed for n in report.notices[notices:]),
            }
            if not apply or not (changed["matched"] or changed["notices"]):
                session.rollback()
                continue
            session.execute(text("RESET ROLE"))
            session.execute(
                text(
                    "INSERT INTO public.platform_audit_events "
                    "(actor_kind, action, target_type, after_state, reason) "
                    "VALUES ('SYSTEM', 'inbound_messages.backfill', 'inbound_messages', CAST(:after AS jsonb), "
                    "'I-109: unmatched replies linked; delivery notices no longer count as replies')"
                ),
                {"after": json.dumps({"workspace_id": str(ws), **changed})},
            )
            session.commit()
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", default=True)
    mode.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)

    from app.core.config import Settings
    from app.db.session import make_session_factory

    report = run(make_session_factory(Settings.current()), apply=args.apply)
    for n in report.notices:
        print(
            f"NOTICE workspace={n.workspace_id} inbound={n.inbound_id} outcomes_removed={n.outcomes_removed} "
            f"sequence_stopped_by_it={n.enrollment_stopped} from={n.sender!r} subject={n.subject!r}"
        )
    for m in report.matched:
        print(
            f"MATCH workspace={m.workspace_id} inbound={m.inbound_id} campaign={m.campaign_id} "
            f"enrollment={m.enrollment_id} class={m.classification} other_sender={m.other_sender} "
            f"stops_active={m.stopped} cancels={m.cancelled} from={m.sender!r} subject={m.subject!r}"
        )
    print(
        f"\n{'APPLIED' if args.apply else 'DRY RUN (nothing changed)'}: "
        f"matched={len(report.matched)} "
        f"(other_sender={sum(m.other_sender for m in report.matched)}, "
        f"active_enrollments_stopped={sum(m.stopped for m in report.matched)}, "
        f"messages_cancelled={sum(m.cancelled for m in report.matched)}) "
        f"notices={len(report.notices)} "
        f"(outcomes_removed={sum(n.outcomes_removed for n in report.notices)}) "
        f"still_unresolved={report.still_unresolved}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
