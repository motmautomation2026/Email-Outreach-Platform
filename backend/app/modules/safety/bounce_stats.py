"""Sent emails and their bounces, for one mailbox or for many campaigns.

The caller has already entered its role and workspace. Diagnostics can contain
recipient addresses: they are classified here and never leave as text.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.db.read_together import read_together
from app.modules.analytics.metrics import ALL_TIME, read_counts
from app.modules.safety.bounce_reasons import BounceReason, tally, top_reasons


class CampaignBounceStats(BaseModel):
    """As in campaign analytics (docs/product/METRICS.md): leads, not emails."""

    contacted: int
    bounced: int
    bounce_rate: float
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
    session: Session, workspace_id: UUID, campaign_ids: Sequence[UUID]
) -> dict[UUID, CampaignBounceStats]:
    """All-time bounce rate and reasons, for campaigns that sent anything."""
    if not campaign_ids:
        return {}

    def reason_rows() -> list[dict[str, Any]]:
        rows = session.execute(
            text(
                """
                SELECT m.campaign_id, b.bounce_type, b.bounce_code, b.detail,
                       count(*) AS n
                FROM public.message_events b
                JOIN public.messages m
                  ON m.workspace_id = b.workspace_id AND m.id = b.message_id
                 AND m.purpose = 'CAMPAIGN'
                WHERE b.workspace_id = :ws AND b.kind = 'BOUNCED'
                  AND b.bounce_type = 'HARD'
                  AND m.campaign_id = ANY(CAST(:cids AS uuid[]))
                GROUP BY 1, 2, 3, 4
                """
            ),
            {"ws": str(workspace_id), "cids": [str(c) for c in campaign_ids]},
        ).mappings()
        return [dict(r) for r in rows]

    counts, reasons = read_together(
        session,
        lambda: read_counts(
            session,
            workspace_id,
            ALL_TIME,
            group_by=["campaign_id"],
            campaign_ids=campaign_ids,
        ),
        reason_rows,
    )
    return {
        campaign_id: CampaignBounceStats(
            contacted=n.contacted,
            bounced=n.bounces,
            bounce_rate=n.bounce_rate,
            top_reasons=top_reasons(
                tally([r for r in reasons if r["campaign_id"] == campaign_id])
            ),
        )
        for campaign_id, n in counts.groups["campaign_id"].items()
        if n.sent
    }
