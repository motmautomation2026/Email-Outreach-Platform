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


def carry_credential_forward(
    session: Session, *, workspace_id: UUID, mailbox_id: UUID, generation: int
) -> bool:
    """Copy an SMTP mailbox's newest earlier credential, still encrypted, to
    `generation` (I-124), so its settings survive a rejected login. A revoked or
    destroyed one is never copied. True if a row was added.

    SMTP only: an OAuth reconnect never needs the old row, and a concurrent token
    refresh may be about to insert this same generation."""
    return bool(
        session.execute(
            text(
                """
                INSERT INTO public.mailbox_connections (
                    workspace_id, mailbox_id, generation, credential_ciphertext,
                    encryption_key_id, nonce, auth_mechanism, granted_scopes,
                    protected_config, expires_at
                )
                SELECT c.workspace_id, c.mailbox_id, :gen, c.credential_ciphertext,
                       c.encryption_key_id, c.nonce, c.auth_mechanism,
                       c.granted_scopes, c.protected_config, c.expires_at
                FROM public.mailbox_connections c
                JOIN public.mailboxes m
                  ON m.workspace_id = c.workspace_id AND m.id = c.mailbox_id
                WHERE c.workspace_id = :ws AND c.mailbox_id = :mbid
                  AND m.provider = 'SMTP'
                  AND c.destroyed_at IS NULL AND c.revoked_at IS NULL
                  AND c.generation = (
                      SELECT max(p.generation) FROM public.mailbox_connections p
                      WHERE p.workspace_id = :ws AND p.mailbox_id = :mbid
                        AND p.generation < :gen)
                ON CONFLICT DO NOTHING
                """
            ),
            {"ws": str(workspace_id), "mbid": str(mailbox_id), "gen": generation},
        ).rowcount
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
    carry_credential_forward(
        session,
        workspace_id=workspace_id,
        mailbox_id=mailbox_id,
        generation=generation + 1,
    )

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
