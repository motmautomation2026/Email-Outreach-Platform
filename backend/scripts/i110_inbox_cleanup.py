# ruff: noqa: E501
"""I-110 clean-up of stored inbound mail, for every workspace.

Per workspace, in one transaction:

1. Dead addresses. A stored "user unknown" / "mailbox not found" notice about an
   address we emailed becomes the hard bounce it is, through the same code as a
   delivery report: the address is suppressed, its active sequences stop, its unsent
   emails are skipped. A reply the notice was counted as is removed.
2. Replies. What is still UNRESOLVED goes through the live matching once more, so a
   real reply is linked (and can stop an ACTIVE sequence) rather than purged.
3. Purge. Every message that is still UNRESOLVED answers no email Outly sent: its
   body, subject and participants are erased. The row stays, with header ids only, and
   nothing reads it. THIS CANNOT BE UNDONE (the mail itself stays in the mailbox).

--dry-run (the default) does all of it and rolls back, so the output is exact but
nothing changes. --apply commits per workspace; an interrupted run is simply started
again. The output shows senders and subjects for review: do not paste it publicly.

It needs the database owner login (`postgres`, the DATABASE_URL user) and stops with
WrongRole otherwise. Run scripts/i109_reply_backfill.py --apply first. See "Clean up
the inbox" in docs/operations/DEPLOYMENT.md.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session


class WrongRole(RuntimeError):
    pass


@dataclass(frozen=True)
class Row:
    """One stored message and what happened to it."""

    workspace_id: UUID
    inbound_id: UUID
    classification: str
    received_at: str
    sender: str
    subject: str
    address: str | None = None
    suppressed: bool = False
    stopped: int = 0
    cancelled: int = 0


@dataclass
class Report:
    bounced: list[Row] = field(default_factory=list)
    matched: list[Row] = field(default_factory=list)
    purged: list[Row] = field(default_factory=list)


def check_role(session: Session) -> None:
    if not session.execute(
        text(
            "SELECT (r.rolsuper OR r.rolbypassrls) "
            "AND has_table_privilege('public.inbound_messages', 'UPDATE') "
            "AND has_table_privilege('public.recipient_outcomes', 'DELETE') "
            "AND has_table_privilege('public.platform_audit_events', 'INSERT') "
            "FROM pg_catalog.pg_roles r WHERE r.rolname = current_user"
        )
    ).scalar():
        raise WrongRole(
            "connect as the database owner (postgres): this login cannot erase "
            "stored mail, or row-level security would hide it"
        )


def _rows(session: Session, ws: UUID, where: str) -> list[Any]:
    session.execute(text("RESET ROLE"))
    return list(
        session.execute(
            text(
                "SELECT id, mailbox_id, provider_message_id, rfc_message_id, in_reply_to, "
                "references_header, received_at, content_text, association_status, "
                "COALESCE(classification, 'HUMAN_REPLY') AS classification, "
                "COALESCE(subject, '') AS subject, "
                "COALESCE(participants->'from'->>'address', '') AS sender "
                "FROM public.inbound_messages "
                f"WHERE workspace_id = :ws AND {where} ORDER BY received_at, id"
            ),
            {"ws": ws},
        ).all()
    )


def _row(ws: UUID, row: Any, **extra: Any) -> Row:
    return Row(
        ws, row.id, row.classification, row.received_at.isoformat(), row.sender, row.subject, **extra
    )


def _apply_dead_addresses(session: Session, ws: UUID, report: Report) -> None:
    from app.modules.replies.dsn import parse_delivery_report
    from app.modules.replies.schemas import NormalizedInboundMessage
    from app.modules.replies.service import ReplySyncService

    service = ReplySyncService(session)
    for row in _rows(session, ws, "classification IS DISTINCT FROM 'BOUNCE'"):
        found = parse_delivery_report(
            from_address=row.sender,
            subject=row.subject,
            headers={},
            content_text=row.content_text,
            report_text=None,
            in_reply_to=row.in_reply_to,
        )
        if found is None or found.bounce_type != "HARD" or not found.failed_recipient:
            continue
        result = service.record_bounce(
            workspace_id=ws,
            mailbox_id=row.mailbox_id,
            normalized=NormalizedInboundMessage(
                provider="UNKNOWN",
                provider_message_id=row.provider_message_id,
                provider_thread_id=None,
                rfc_message_id=row.rfc_message_id,
                in_reply_to=row.in_reply_to,
                references=(row.references_header or "").split(),
                from_address=row.sender,
                from_name=None,
                to_addresses=[],
                cc_addresses=[],
                bcc_addresses=[],
                subject=row.subject,
                content_text=None,
                content_html=None,
                received_at=row.received_at,
                classification="BOUNCE",
                delivery_report=found,
            ),
        )
        session.execute(text("RESET ROLE"))
        if result is not None and result.message_id is None:
            continue  # not about an address this mailbox emailed
        ids = {"ws": ws, "id": row.id}
        session.execute(
            text(
                "DELETE FROM public.recipient_outcomes "
                "WHERE workspace_id = :ws AND inbound_message_id = :id AND kind = 'REPLIED'"
            ),
            ids,
        )
        session.execute(
            text(
                "UPDATE public.inbound_outreach_links SET status = 'REJECTED', matched_at = NULL "
                "WHERE workspace_id = :ws AND inbound_message_id = :id"
            ),
            ids,
        )
        # Stored like this it is no reply: step 3 erases its content.
        session.execute(
            text(
                "UPDATE public.inbound_messages "
                "SET classification = 'BOUNCE', association_status = 'UNRESOLVED' "
                "WHERE workspace_id = :ws AND id = :id"
            ),
            ids,
        )
        report.bounced.append(
            _row(
                ws,
                row,
                address=found.failed_recipient,
                suppressed=bool(result and result.suppression_created),
                stopped=result.enrollments_stopped if result else 0,
                cancelled=result.messages_cancelled if result else 0,
            )
        )


_UNPURGED = (
    "association_status = 'UNRESOLVED' "
    "AND (participants <> '{}'::jsonb OR subject IS NOT NULL OR content_text IS NOT NULL)"
)


def _match_replies(session: Session, ws: UUID, report: Report) -> None:
    from app.modules.replies.service import ReplySyncService

    before = {row.id: row for row in _rows(session, ws, _UNPURGED)}
    service = ReplySyncService(session)
    effects: dict[UUID, tuple[int, int]] = {}
    for mailbox_id in {row.mailbox_id for row in before.values()}:
        for stored in service.repository.find_unresolved_inbound_messages(
            workspace_id=ws, mailbox_id=mailbox_id, limit=1_000_000
        ):
            result = service.reconcile_inbound_message(
                workspace_id=ws, mailbox_id=mailbox_id, row=stored
            )
            effects[stored["id"]] = result[1:] if result else (0, 0)
    left = {row.id for row in _rows(session, ws, _UNPURGED)}
    for inbound_id, row in before.items():
        if inbound_id not in left:
            stopped, cancelled = effects[inbound_id]
            report.matched.append(_row(ws, row, stopped=stopped, cancelled=cancelled))


def _purge(session: Session, ws: UUID, report: Report) -> None:
    rows = _rows(session, ws, _UNPURGED)
    report.purged.extend(_row(ws, row) for row in rows)
    ids = {"ws": ws, "ids": [row.id for row in rows]}
    session.execute(
        text(
            "UPDATE public.inbound_messages "
            "SET participants = '{}'::jsonb, subject = NULL, content_text = NULL "
            "WHERE workspace_id = :ws AND id = ANY(:ids)"
        ),
        ids,
    )
    # A reply's conversation is dated by its replies, not by the mail just purged.
    session.execute(
        text(
            "UPDATE public.conversations c SET latest_activity_at = r.latest "
            "FROM (SELECT conversation_id, max(received_at) AS latest FROM public.inbound_messages "
            "      WHERE workspace_id = :ws AND association_status = 'MATCHED' GROUP BY conversation_id) r "
            "WHERE c.workspace_id = :ws AND c.id = r.conversation_id AND c.latest_activity_at > r.latest "
            "AND c.id IN (SELECT conversation_id FROM public.inbound_messages "
            "             WHERE workspace_id = :ws AND id = ANY(:ids))"
        ),
        ids,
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
            done = (len(report.bounced), len(report.matched), len(report.purged))
            _apply_dead_addresses(session, ws, report)
            _match_replies(session, ws, report)
            _purge(session, ws, report)
            changed = {
                "bounced": len(report.bounced) - done[0],
                "matched": len(report.matched) - done[1],
                "purged": len(report.purged) - done[2],
            }
            if not apply or not any(changed.values()):
                session.rollback()
                continue
            session.execute(
                text(
                    "INSERT INTO public.platform_audit_events "
                    "(actor_kind, action, target_type, after_state, reason) "
                    "VALUES ('SYSTEM', 'inbound_messages.purge', 'inbound_messages', CAST(:after AS jsonb), "
                    "'I-110: mail that answers no Outly email erased; dead addresses suppressed')"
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
    for name, rows in (
        ("BOUNCE", report.bounced),
        ("MATCH", report.matched),
        ("PURGE", report.purged),
    ):
        for r in rows:
            effect = f" stops_active={r.stopped} cancels={r.cancelled}" if name != "PURGE" else ""
            if name == "BOUNCE":
                effect = f" address={r.address} newly_suppressed={r.suppressed}{effect}"
            print(
                f"{name} workspace={r.workspace_id} inbound={r.inbound_id} received={r.received_at} "
                f"class={r.classification}{effect} from={r.sender!r} subject={r.subject!r}"
            )
    print(
        f"\n{'APPLIED' if args.apply else 'DRY RUN (nothing changed)'}: "
        f"bounced={len(report.bounced)} "
        f"(newly_suppressed={sum(r.suppressed for r in report.bounced)}, "
        f"sequences_stopped={sum(r.stopped for r in report.bounced)}) "
        f"matched={len(report.matched)} "
        f"(sequences_stopped={sum(r.stopped for r in report.matched)}) "
        f"purged={len(report.purged)}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
