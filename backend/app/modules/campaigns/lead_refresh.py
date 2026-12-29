"""Refresh lead data in emails that are not sent yet (I-118, ADR-0026 §8).

Emails render from a snapshot of the lead's values. When a lead changes (edit,
re-import), its ACTIVE enrollments take the new values and their unsent, unclaimed
emails are rendered again, whether the campaign is running or paused. Nothing is
re-timed; sent and claimed emails and erased leads never change."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol
from uuid import UUID

from sqlalchemy import event, text
from sqlalchemy.orm import Session

from app.modules.campaigns.reconcile import ContentUpdate, ReconcileService
from app.modules.personalization.version import CAMPAIGN_TYPE_STANDARD

logger = logging.getLogger(__name__)

REFRESH_TASK = "campaigns.refresh_lead_data"

LIVE_CAMPAIGNS_OF_LEADS_SQL = f"""
    SELECT DISTINCT e.campaign_id
    FROM campaign_enrollments e
    JOIN campaigns c ON c.workspace_id = e.workspace_id AND c.id = e.campaign_id
    WHERE e.workspace_id = :workspace_id
      AND e.lead_id = ANY(CAST(:lead_ids AS uuid[])) AND e.state = 'ACTIVE'
      AND c.status IN ('SCHEDULED', 'RUNNING', 'PAUSED')
      AND c.campaign_type = '{CAMPAIGN_TYPE_STANDARD}'
"""  # noqa: S608 -- a constant


class LeadRefreshRepository(Protocol):
    """What LeadRefreshService needs from CampaignWorkerRepository."""

    def lead_refresh_type(
        self, *, workspace_id: UUID, campaign_id: UUID
    ) -> str | None: ...

    def lead_refresh_guard_ready(self) -> bool: ...

    def lock_enrollments_for_lead_refresh(self, **kwargs: Any) -> list[str]: ...

    def refresh_enrollment_variables(
        self, *, workspace_id: UUID, enrollment_ids: Sequence[UUID | str]
    ) -> dict[str, dict[str, Any]]: ...

    def fetch_unsent_messages(self, **kwargs: Any) -> Sequence[Mapping[str, Any]]: ...

    def rewrite_unsent_content(self, **kwargs: Any) -> bool: ...


@dataclass
class LeadRefreshSummary:
    fetched: int = 0
    leads_refreshed: int = 0
    emails_updated: int = 0
    last_id: UUID | None = None


class LeadRefreshService:
    def __init__(self, repo: LeadRefreshRepository) -> None:
        self.repo = repo

    def refresh_batch(
        self,
        *,
        workspace_id: UUID,
        campaign_id: UUID,
        limit: int,
        lead_ids: Sequence[str] | None = None,
        after_id: UUID | None = None,
    ) -> LeadRefreshSummary:
        """One bounded batch, in enrollment order; the caller commits. Repeating it
        changes nothing: only a snapshot or an email that differs is written."""
        summary = LeadRefreshSummary()
        # Personalized campaigns keep the captured values (ADR-0026 §6).
        if (
            self.repo.lead_refresh_type(
                workspace_id=workspace_id, campaign_id=campaign_id
            )
            != CAMPAIGN_TYPE_STANDARD
        ):
            return summary
        enrollments = self.repo.lock_enrollments_for_lead_refresh(
            workspace_id=workspace_id,
            campaign_id=campaign_id,
            lead_ids=lead_ids,
            after_id=after_id,
            limit=limit,
        )
        if not enrollments:
            return summary
        summary.fetched = len(enrollments)
        summary.last_id = UUID(enrollments[-1])
        summary.leads_refreshed = len(
            self.repo.refresh_enrollment_variables(
                workspace_id=workspace_id, enrollment_ids=enrollments
            )
        )
        if not self.repo.lead_refresh_guard_ready():
            logger.warning(
                "LEAD_REFRESH_RENDER_SKIPPED reason=migration_0062_missing campaign=%s",
                campaign_id,
            )
            return summary
        # Read after the refresh, so each row carries the new values.
        for row in self.repo.fetch_unsent_messages(
            workspace_id=workspace_id,
            campaign_id=campaign_id,
            enrollment_ids=enrollments,
        ):
            content: ContentUpdate | None = ReconcileService._changed_content(row)
            if content is not None and self.repo.rewrite_unsent_content(
                workspace_id=workspace_id,
                message_id=UUID(str(row["id"])),
                expected_status=row["status"],
                content=content,
            ):
                summary.emails_updated += 1
        return summary


def refresh_after_lead_change(
    session: Session, *, workspace_id: UUID, lead_id: UUID
) -> None:
    """Ask a worker to refresh the lead's live campaigns once this transaction has
    committed. A lost publish never fails the edit: "Refresh lead data" on the
    campaign, or a resume, does the same work later."""
    live = session.execute(
        text(LIVE_CAMPAIGNS_OF_LEADS_SQL + " LIMIT 1"),
        {"workspace_id": str(workspace_id), "lead_ids": [str(lead_id)]},
    ).first()
    if live is None:
        return

    def publish(_session: Session) -> None:
        from app.services.task_dispatch import get_task_producer

        try:
            get_task_producer().send_task(
                REFRESH_TASK,
                kwargs={
                    "workspace_id": str(workspace_id),
                    "lead_ids": [str(lead_id)],
                    "trigger": "lead_change",
                },
                queue="campaigns",
            )
        except Exception:
            logger.exception("LEAD_REFRESH_DISPATCH_FAILED lead=%s", lead_id)

    event.listen(session, "after_commit", publish, once=True)
