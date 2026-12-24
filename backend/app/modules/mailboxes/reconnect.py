"""The one implementation of "the provider rejected this mailbox's credentials"
(I-80 reply sync, I-81 campaign send and Send-test).

app_guard_mailbox_generation (0009) only lets a mailbox leave CONNECTED with a
higher current_connection_generation, which also fences workers still holding
the revoked credential. The write is guarded on the failing credential's
generation, so a reconnect (or token rotation) that committed meanwhile is never
overwritten, and only the caller that actually changed the state notifies.
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.modules.notifications.managers import notify_managers_once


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
    consequence = (
        "Replies can't be read."
        if source == "reply_sync"
        else "Sending from it is on hold."
    )
    who = f"Mailbox {mailbox_label}" if mailbox_label else "A mailbox"
    notify_managers_once(
        session,
        workspace_id=workspace_id,
        event_type="mailbox.reconnect_required",
        aggregate_type="mailbox",
        aggregate_id=mailbox_id,
        semantic_key=f"{mailbox_id}:{generation}",
        payload={"provider": provider, "generation": generation, "source": source},
        summary=f"{who} needs reconnecting. {consequence}",
        resource_link=f"/app/mailboxes/{mailbox_id}",
    )
    return True
