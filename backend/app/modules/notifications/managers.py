"""One in-app notification to each manager of a workspace, once per event."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.modules.notifications.service import NotificationService


def notify_managers_once(
    session: Session,
    *,
    workspace_id: UUID,
    event_type: str,
    aggregate_type: str,
    aggregate_id: UUID,
    semantic_key: str,
    payload: Mapping[str, Any],
    summary: str,
    resource_link: str,
) -> bool:
    """Record the event and notify every active MANAGER/ADMIN/OWNER. The event's
    semantic key makes a repeat a no-op. The caller must already be
    app_worker_general in this workspace (the role that may write both). Does not
    commit. True if the event was new."""
    now = datetime.now(UTC)
    event_id = session.execute(
        text(
            """
            INSERT INTO public.domain_events (
                id, workspace_id, event_type, aggregate_type, aggregate_id,
                semantic_key, occurred_at, recorded_at, payload
            ) VALUES (
                :id, :ws, :event_type, :aggregate_type, :aggregate_id,
                :key, :now, :now, CAST(:payload AS jsonb)
            )
            ON CONFLICT (workspace_id, event_type, semantic_key) DO NOTHING
            RETURNING id
            """
        ),
        {
            "id": str(uuid4()),
            "ws": str(workspace_id),
            "event_type": event_type,
            "aggregate_type": aggregate_type,
            "aggregate_id": str(aggregate_id),
            "key": semantic_key,
            "now": now,
            "payload": json.dumps(payload),
        },
    ).scalar()
    if event_id is None:
        return False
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
            notification_type=event_type,
            source_event_id=UUID(str(event_id)),
            summary=summary,
            resource_link=resource_link,
        )
    return True
