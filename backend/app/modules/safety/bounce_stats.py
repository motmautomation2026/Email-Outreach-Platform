"""Sent emails and their bounces, for one mailbox or for many campaigns.

The caller has already entered its role and workspace. Diagnostics can contain
recipient addresses: they are classified here and never leave as text.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from itertools import groupby
from typing import Any
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.modules.safety.bounce_reasons import BounceReason, tally, top_reasons
from app.modules.safety.thresholds import rate_percent


class CampaignBounceStats(BaseModel):
    sent: int
    hard_bounced: int
    bounce_rate: float  # hard_bounced as a percentage of sent
    top_reasons: list[BounceReason]


def mailbox_bounce_rows(
    session: Session,
    *,
    workspace_id: UUID,
    mailbox_id: UUID,
    since: datetime,
    until: datetime | None = None,
) -> list[dict[str, Any]]:
    """Emails accepted in the period, grouped by what (if anything) bounced them."""
    rows = session.execute(
        text(
            """
                SELECT b.bounce_type, b.bounce_code, b.detail, count(*) AS n
                FROM public.messages m
                LEFT JOIN public.message_events b
                  ON b.workspace_id = m.workspace_id AND b.message_id = m.id
                 AND b.kind = 'BOUNCED'
                WHERE m.workspace_id = :ws AND m.mailbox_id = :mid
                  AND m.status = 'SENT' AND m.accepted_at >= :since
                  AND (CAST(:until AS timestamptz) IS NULL
                       OR m.accepted_at <= CAST(:until AS timestamptz))
                GROUP BY 1, 2, 3
                """
        ),
        {
            "ws": str(workspace_id),
            "mid": str(mailbox_id),
            "since": since,
            "until": until,
        },
    ).mappings()
    return [dict(r) for r in rows]


def campaign_bounce_stats(
    session: Session, workspace_id: UUID, campaign_ids: Sequence[Any]
) -> dict[UUID, CampaignBounceStats]:
    """Hard bounces over emails sent, for campaigns that sent anything."""
    if not campaign_ids:
        return {}
    rows = (
        session.execute(
            text(
                """
                SELECT m.campaign_id, b.bounce_type, b.bounce_code, b.detail,
                       count(*) AS n
                FROM public.messages m
                LEFT JOIN public.message_events b
                  ON b.workspace_id = m.workspace_id AND b.message_id = m.id
                 AND b.kind = 'BOUNCED' AND b.bounce_type = 'HARD'
                WHERE m.workspace_id = :ws AND m.status = 'SENT'
                  AND m.campaign_id = ANY(CAST(:cids AS uuid[]))
                GROUP BY 1, 2, 3, 4
                ORDER BY 1
                """
            ),
            {"ws": str(workspace_id), "cids": [str(c) for c in campaign_ids]},
        )
        .mappings()
        .all()
    )
    out: dict[UUID, CampaignBounceStats] = {}
    for campaign_id, group in groupby(rows, key=lambda r: r["campaign_id"]):
        mine = [dict(r) for r in group]
        counts = tally(mine)
        sent, hard = sum(int(r["n"]) for r in mine), counts.total()
        out[campaign_id] = CampaignBounceStats(
            sent=sent,
            hard_bounced=hard,
            bounce_rate=rate_percent(hard, sent),
            top_reasons=top_reasons(counts),
        )
    return out
