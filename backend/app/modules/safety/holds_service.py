"""Listing and releasing a mailbox's safety holds, as the signed-in person.

A hold is placed by automatic protection (a critical bounce rate) or by reply sync
(a provider checkpoint that expired). While one is active the mailbox does not
send. Only a person with the mailboxes.manage permission can release one, and each
release is recorded in the audit log.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.api.deps import WorkspaceContext
from app.core.audit import record_user_audit
from app.core.errors import AppError
from app.db.read_together import read_together
from app.modules.safety.bounce_reasons import BounceReason, tally, top_reasons
from app.modules.safety.bounce_stats import mailbox_bounce_rows
from app.modules.safety.evaluator import (
    AUTO_BOUNCE_PREFIX,
    EVALUATION_WINDOW,
    end_of_utc_day,
    hold_numbers,
)

HoldKind = Literal["HIGH_BOUNCE_RATE", "RESYNC", "OTHER"]
_RESYNC_PREFIX = "resync:"


def hold_kind(source_work_identity: str) -> HoldKind:
    if source_work_identity.startswith(AUTO_BOUNCE_PREFIX):
        return "HIGH_BOUNCE_RATE"
    if source_work_identity.startswith(_RESYNC_PREFIX):
        return "RESYNC"
    return "OTHER"


class SafetyHoldOut(BaseModel):
    id: UUID
    kind: HoldKind
    status: Literal["ACTIVE", "RESOLVED"]
    reason: str
    created_at: datetime
    resolved_at: datetime | None = None
    # HIGH_BOUNCE_RATE only: the numbers the hold was placed on, and what the
    # bounces of those seven days said (filled in by the listing).
    bounce_rate: float | None = None
    bounced: int | None = None
    sent: int | None = None
    top_reasons: list[BounceReason] = []


class MailboxBounceHold(BaseModel):
    """The active bounce hold, as the mailbox badge shows it. The numbers are None
    if the hold's text does not state them."""

    held_at: datetime
    bounce_rate: float | None = None
    bounced: int | None = None
    sent: int | None = None


class HeldMailbox(BaseModel):
    id: UUID
    email_address: str


class CampaignBounceHold(BaseModel):
    mailboxes: list[HeldMailbox]
    waiting: int  # unsent emails of the campaign behind those mailboxes


def _numbers(reason: str) -> dict[str, Any]:
    numbers = hold_numbers(reason)
    if numbers is None:
        return {}
    return dict(zip(("bounce_rate", "bounced", "sent"), numbers, strict=True))


def active_bounce_holds(
    session: Session, workspace_id: UUID
) -> dict[UUID, MailboxBounceHold]:
    """The workspace's mailboxes that automatic protection is holding."""
    rows = session.execute(
        text(
            """
            SELECT target_mailbox_id, reason, created_at FROM public.safety_holds
            WHERE workspace_id = :ws AND status = 'ACTIVE'
              AND source_work_identity LIKE :prefix
            ORDER BY created_at
            """
        ),
        {"ws": str(workspace_id), "prefix": f"{AUTO_BOUNCE_PREFIX}%"},
    ).mappings()
    return {
        UUID(str(r["target_mailbox_id"])): MailboxBounceHold(
            held_at=r["created_at"], **_numbers(r["reason"])
        )
        for r in rows
    }


def campaign_bounce_holds(
    session: Session, workspace_id: UUID, campaign_ids: Sequence[Any]
) -> dict[UUID, CampaignBounceHold]:
    """Launched campaigns with a sender mailbox on a bounce hold."""
    if not campaign_ids:
        return {}
    rows = session.execute(
        text(
            """
            SELECT cm.campaign_id, mb.id, mb.original_address,
                   (SELECT count(*) FROM public.messages m
                    WHERE m.workspace_id = cm.workspace_id
                      AND m.campaign_id = cm.campaign_id AND m.mailbox_id = mb.id
                      AND m.status IN ('SCHEDULED', 'RETRY_SCHEDULED', 'QUEUED')
                   ) AS waiting
            FROM public.campaign_mailboxes cm
            JOIN public.campaigns c
              ON c.workspace_id = cm.workspace_id AND c.id = cm.campaign_id
             AND c.status IN ('SCHEDULED', 'RUNNING', 'PAUSED')
            JOIN public.mailboxes mb
              ON mb.workspace_id = cm.workspace_id AND mb.id = cm.mailbox_id
            WHERE cm.workspace_id = :ws AND cm.active
              AND cm.campaign_id = ANY(CAST(:cids AS uuid[]))
              AND EXISTS (
                  SELECT 1 FROM public.safety_holds h
                  WHERE h.workspace_id = cm.workspace_id
                    AND h.target_mailbox_id = mb.id AND h.status = 'ACTIVE'
                    AND h.source_work_identity LIKE :prefix
              )
            ORDER BY cm.campaign_id, mb.original_address
            """
        ),
        {
            "ws": str(workspace_id),
            "cids": [str(c) for c in campaign_ids],
            "prefix": f"{AUTO_BOUNCE_PREFIX}%",
        },
    ).mappings()
    out: dict[UUID, CampaignBounceHold] = {}
    for r in rows:
        hold = out.setdefault(
            r["campaign_id"], CampaignBounceHold(mailboxes=[], waiting=0)
        )
        hold.mailboxes.append(
            HeldMailbox(id=r["id"], email_address=r["original_address"])
        )
        hold.waiting += int(r["waiting"])
    return out


def _out(row: Any) -> SafetyHoldOut:
    return SafetyHoldOut(
        id=row["id"],
        kind=hold_kind(row["source_work_identity"]),
        status=row["status"],
        reason=row["reason"],
        created_at=row["created_at"],
        resolved_at=row["resolved_at"],
        **_numbers(row["reason"]),
    )


_COLUMNS = "id, source_work_identity, status, reason, created_at, resolved_at"


class SafetyHoldService:
    def __init__(self, session: Session) -> None:
        self.session = session

    def _require_mailbox(self, context: WorkspaceContext, mailbox_id: UUID) -> None:
        found = self.session.execute(
            text(
                "SELECT 1 FROM public.mailboxes "
                "WHERE workspace_id = :ws AND id = :mid"
            ),
            {"ws": str(context.workspace_id), "mid": str(mailbox_id)},
        ).first()
        if found is None:
            raise AppError("not_found", "Mailbox not found", status_code=404)

    def list_active(
        self, context: WorkspaceContext, mailbox_id: UUID
    ) -> list[SafetyHoldOut]:
        active = text(
            f"""
            SELECT {_COLUMNS} FROM public.safety_holds
            WHERE workspace_id = :ws AND target_mailbox_id = :mid
              AND status = 'ACTIVE'
            ORDER BY created_at DESC
            """  # noqa: S608 -- _COLUMNS is a constant
        )
        ids = {"ws": str(context.workspace_id), "mid": str(mailbox_id)}
        _, rows = read_together(
            self.session,
            lambda: self._require_mailbox(context, mailbox_id),
            lambda: self.session.execute(active, ids).mappings().all(),
        )
        holds = [_out(r) for r in rows]
        for hold in holds:
            if hold.kind == "HIGH_BOUNCE_RATE":
                bounces = mailbox_bounce_rows(
                    self.session,
                    workspace_id=context.workspace_id,
                    mailbox_id=mailbox_id,
                    since=hold.created_at - EVALUATION_WINDOW,
                    until=hold.created_at,
                )
                hold.top_reasons = top_reasons(tally(bounces))
        return holds

    def release(
        self, context: WorkspaceContext, mailbox_id: UUID, hold_id: UUID
    ) -> SafetyHoldOut:
        """Release one hold. Releasing a hold that is already released changes
        nothing, so a double click or a retry is harmless."""
        self._require_mailbox(context, mailbox_id)
        params = {
            "ws": str(context.workspace_id),
            "mid": str(mailbox_id),
            "hid": str(hold_id),
        }
        select = text(
            f"""
            SELECT {_COLUMNS} FROM public.safety_holds
            WHERE workspace_id = :ws AND target_mailbox_id = :mid AND id = :hid
            """  # noqa: S608 -- _COLUMNS is a constant
        )
        row = self.session.execute(select, params).mappings().first()
        if row is None:
            raise AppError("not_found", "Safety hold not found", status_code=404)
        if row["status"] != "ACTIVE":
            return _out(row)

        released = self.session.execute(
            text(
                """
                UPDATE public.safety_holds
                SET status = 'RESOLVED',
                    resolved_at = pg_catalog.transaction_timestamp()
                WHERE workspace_id = :ws AND target_mailbox_id = :mid AND id = :hid
                  AND status = 'ACTIVE'
                """
            ),
            params,
        )
        if not getattr(released, "rowcount", 0):
            # Someone released it between the read and the write.
            return _out(self.session.execute(select, params).mappings().one())

        after = self.session.execute(select, params).mappings().one()
        kind = hold_kind(row["source_work_identity"])
        # resolved_at is the marker the evaluator reads: no new bounce hold on this
        # mailbox for the rest of that UTC day.
        until = (
            {"no_auto_hold_until": end_of_utc_day(after["resolved_at"]).isoformat()}
            if kind == "HIGH_BOUNCE_RATE"
            else {}
        )
        record_user_audit(
            self.session,
            context,
            action="mailbox.safety_hold_released",
            target_type="mailbox",
            target_id=mailbox_id,
            after_state={
                "hold_id": str(hold_id),
                "kind": kind,
                "reason": row["reason"],
                **until,
            },
        )
        return _out(after)
