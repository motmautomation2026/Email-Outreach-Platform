"""The one implementation of "the provider rejected this mailbox's credentials"
(I-80 reply sync, I-81 campaign send and Send-test).

app_guard_mailbox_generation (0009) only lets a mailbox leave CONNECTED with a
higher current_connection_generation, which also fences workers still holding
the revoked credential. The write is guarded on the failing credential's
generation, so a reconnect (or token rotation) that committed meanwhile is never
overwritten, and only the caller that actually changed the state notifies.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.modules.notifications.service import NotificationService


def _as(session: Session, role: str, workspace_id: UUID) -> None:
    session.execute(text(f"RESET ROLE; SET LOCAL ROLE {role}"))
    session.execute(
        text("SELECT set_config('app.workspace_id', :ws, true)"),
        {"ws": str(workspace_id)},
    )


def mark_reconnect_required(
    session: Session,
    *,
    role: str,
    workspace_id: UUID,
    mailbox_id: UUID,
    generation: int,
    provider: str,
    source: str,
    mailbox_label: str | None,
) -> bool:
    """Move a CONNECTED mailbox at `generation` to RECONNECT_REQUIRED/DEGRADED
    (as `role`, the caller's runtime role) and notify its managers once per
    broken generation. Does not commit. True if this call changed the state."""
    _as(session, role, workspace_id)
    changed = session.execute(
        text(
            """
            UPDATE public.mailboxes
            SET connection_state = 'RECONNECT_REQUIRED',
                health_state = 'DEGRADED',
                connected_generation = NULL,
                current_connection_generation = :gen + 1
            WHERE workspace_id = :ws AND id = :mbid
              AND connection_state = 'CONNECTED'
              AND current_connection_generation = :gen
            """
        ),
        {"ws": str(workspace_id), "mbid": str(mailbox_id), "gen": generation},
    ).rowcount
    if not changed:
        return False

    # The event is the notification source; its semantic key makes a second
    # path failing on the same generation a no-op. app_worker_general may write
    # events and notifications; the runtime roles above may not.
    _as(session, "app_worker_general", workspace_id)
    now = datetime.now(UTC)
    event_id = session.execute(
        text(
            """
            INSERT INTO public.domain_events (
                id, workspace_id, event_type, aggregate_type, aggregate_id,
                semantic_key, occurred_at, recorded_at, payload
            ) VALUES (
                :id, :ws, 'mailbox.reconnect_required', 'mailbox', :mbid,
                :key, :now, :now, CAST(:payload AS jsonb)
            )
            ON CONFLICT (workspace_id, event_type, semantic_key) DO NOTHING
            RETURNING id
            """
        ),
        {
            "id": str(uuid4()),
            "ws": str(workspace_id),
            "mbid": str(mailbox_id),
            "key": f"{mailbox_id}:{generation}",
            "now": now,
            "payload": json.dumps(
                {"provider": provider, "generation": generation, "source": source}
            ),
        },
    ).scalar()
    if event_id is None:
        return True

    consequence = (
        "Replies can't be read."
        if source == "reply_sync"
        else "Sending from it is on hold."
    )
    who = f"Mailbox {mailbox_label}" if mailbox_label else "A mailbox"
    summary = f"{who} needs reconnecting. {consequence}"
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
            notification_type="mailbox.reconnect_required",
            source_event_id=UUID(str(event_id)),
            summary=summary,
            resource_link=f"/app/mailboxes/{mailbox_id}",
        )
    return True
