"""Stuck-planning alert (I-91, ADR-0026 §4).

The scheduler only finds the jobs (it may read, not write, planning jobs); this
runs in a worker as app_worker_general, which may write domain events and
notifications. One notification per MANAGER+ per job state: the domain event is
keyed on (job id, job version), so a repeat for the same state is a no-op and a
new failure after a retry notifies again (the I-80 pattern).
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.modules.campaigns.planning_failures import STEP_LABELS
from app.modules.notifications.service import NotificationService

logger = logging.getLogger(__name__)

NOTIFICATION_TYPE = "campaign.planning_stuck"


def notify_planning_stuck(
    session: Session, *, workspace_id: UUID, campaign_id: UUID, job_id: UUID
) -> bool:
    """Notify the workspace's managers about one stuck or failed planning job.
    Does not commit. True if a new notification event was recorded."""
    session.execute(text("RESET ROLE; SET LOCAL ROLE app_worker_general"))
    session.execute(
        text("SELECT set_config('app.workspace_id', :ws, true)"),
        {"ws": str(workspace_id)},
    )
    job = (
        session.execute(
            text(
                """
                SELECT j.phase, j.state, j.version, j.error_reason, c.name
                FROM public.campaign_planning_jobs j
                JOIN public.campaigns c ON c.workspace_id = j.workspace_id
                                       AND c.id = j.campaign_id
                WHERE j.workspace_id = :ws AND j.campaign_id = :cid AND j.id = :jid
                """
            ),
            {"ws": str(workspace_id), "cid": str(campaign_id), "jid": str(job_id)},
        )
        .mappings()
        .first()
    )
    if job is None or job["state"] == "READY":
        return False  # finished (or retried and finished) since the scheduler looked

    now = datetime.now(UTC)
    event_id = session.execute(
        text(
            """
            INSERT INTO public.domain_events (
                id, workspace_id, event_type, aggregate_type, aggregate_id,
                semantic_key, occurred_at, recorded_at, payload
            ) VALUES (
                :id, :ws, 'campaign.planning_stuck', 'campaign_planning_job', :jid,
                :key, :now, :now, CAST(:payload AS jsonb)
            )
            ON CONFLICT (workspace_id, event_type, semantic_key) DO NOTHING
            RETURNING id
            """
        ),
        {
            "id": str(uuid4()),
            "ws": str(workspace_id),
            "jid": str(job_id),
            "key": f"{job_id}:{job['version']}",
            "now": now,
            "payload": json.dumps(
                {
                    "campaign_id": str(campaign_id),
                    "phase": job["phase"],
                    "state": job["state"],
                }
            ),
        },
    ).scalar()
    if event_id is None:
        return False

    step = STEP_LABELS.get(job["phase"], "Preparing the campaign")
    if job["state"] == "FAILED":
        summary = (
            f'Preparing leads for "{job["name"]}" failed at "{step}": '
            f"{job['error_reason'] or 'no reason recorded'}. "
            "Open the campaign and click Retry preparation."
        )
    else:
        summary = (
            f'Preparing leads for "{job["name"]}" has not moved for 15 minutes '
            f'("{step}"). Nothing is sent to these leads until it finishes.'
        )
    managers = session.execute(
        text(
            """
            SELECT user_id FROM public.workspace_memberships
            WHERE workspace_id = :ws AND status = 'ACTIVE'
              AND role_code IN ('MANAGER', 'ADMIN', 'OWNER')
            """
        ),
        {"ws": str(workspace_id)},
    ).all()
    notifications = NotificationService(session)
    for (user_id,) in managers:
        notifications.create_notification(
            workspace_id=workspace_id,
            recipient_user_id=UUID(str(user_id)),
            notification_type=NOTIFICATION_TYPE,
            source_event_id=UUID(str(event_id)),
            summary=summary[:1000],
            resource_link=f"/app/campaigns/{campaign_id}/overview",
        )
    logger.warning(
        "CAMPAIGN_PLANNING_STUCK_NOTIFIED workspace=%s campaign=%s job=%s phase=%s "
        "state=%s managers=%d",
        workspace_id,
        campaign_id,
        job_id,
        job["phase"],
        job["state"],
        len(managers),
    )
    return True
