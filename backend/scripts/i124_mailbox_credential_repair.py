# ruff: noqa: E501
"""I-124: list every mailbox whose current connection generation has no credential
row, and restore the row where that is safe.

A rejected login moves the mailbox to a new generation (I-80/I-81). Before the I-124
fix no credential row was written for it, so an SMTP mailbox lost its saved settings.

  RESTORE            SMTP: copy the newest earlier credential, unchanged and still
                     encrypted, to the current generation. The mailbox stays
                     RECONNECT_REQUIRED: reconnect it on its page, which checks the login.
  ENTER_PASSWORD     SMTP with no earlier credential left: enter the settings again.
  RECONNECT_OAUTH    Gmail/Microsoft: normal, "Reconnect" gets a new token.
  NONE_DISCONNECTED  Someone disconnected it: normal, never restored.

--dry-run (the default) is read-only, enforced by the database. --apply only inserts
the RESTORE rows, one transaction per workspace, and is safe to run again. No
credential is decrypted or printed.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session

_FIND = """
    SELECT m.id, m.original_address, m.provider, m.connection_state,
           m.current_connection_generation AS generation,
           (SELECT c.destroyed_at IS NULL AND c.revoked_at IS NULL
              FROM public.mailbox_connections c
             WHERE c.workspace_id = m.workspace_id AND c.mailbox_id = m.id
               AND c.generation < m.current_connection_generation
             ORDER BY c.generation DESC LIMIT 1) AS restorable
    FROM public.mailboxes m
    WHERE m.workspace_id = :ws
      AND NOT EXISTS (
          SELECT 1 FROM public.mailbox_connections c
           WHERE c.workspace_id = m.workspace_id AND c.mailbox_id = m.id
             AND c.generation = m.current_connection_generation)
    ORDER BY m.original_address, m.id
"""

# The event mark_reconnect_required records: which path saw the rejected login, and when.
_CAUSE = """
    SELECT payload->>'source' AS source, occurred_at FROM public.domain_events
    WHERE workspace_id = :ws AND event_type = 'mailbox.reconnect_required'
      AND semantic_key = :key
"""


@dataclass
class Gap:
    workspace_id: UUID
    mailbox_id: UUID
    address: str
    provider: str
    state: str
    generation: int
    action: str
    source: str | None = None
    occurred_at: datetime | None = None


def _action(provider: str, state: str, restorable: bool | None) -> str:
    if state == "DISCONNECTED":
        return "NONE_DISCONNECTED"
    if provider != "SMTP":
        return "RECONNECT_OAUTH"
    return "RESTORE" if restorable else "ENTER_PASSWORD"


def run(session_factory: Callable[[], Session], *, apply: bool) -> list[Gap]:
    from app.modules.mailboxes.reconnect import carry_credential_forward
    from app.modules.sending.repository import _safe_set_role, _safe_set_workspace

    gaps: list[Gap] = []
    with session_factory() as session:
        _safe_set_role(session, "app_scheduler")  # reads mailboxes across workspaces (0011)
        _safe_set_workspace(session, None)
        workspaces = [
            UUID(str(w))
            for w in session.execute(
                text("SELECT DISTINCT workspace_id FROM public.mailboxes ORDER BY 1")
            ).scalars()
        ]
        session.rollback()
        for ws in workspaces:
            if not apply:
                session.execute(text("SET TRANSACTION READ ONLY"))
            _safe_set_role(session, "app_worker_send")
            _safe_set_workspace(session, ws)
            found = [
                Gap(
                    workspace_id=ws,
                    mailbox_id=UUID(str(r["id"])),
                    address=r["original_address"],
                    provider=r["provider"],
                    state=r["connection_state"],
                    generation=r["generation"],
                    action=_action(r["provider"], r["connection_state"], r["restorable"]),
                )
                for r in session.execute(text(_FIND), {"ws": str(ws)}).mappings()
            ]
            for gap in found:
                if apply and gap.action == "RESTORE":
                    carry_credential_forward(
                        session,
                        workspace_id=ws,
                        mailbox_id=gap.mailbox_id,
                        generation=gap.generation,
                    )
            _safe_set_role(session, "app_worker_general")
            for gap in found:
                cause = session.execute(
                    text(_CAUSE),
                    {"ws": str(ws), "key": f"{gap.mailbox_id}:{gap.generation - 1}"},
                ).first()
                if cause:
                    gap.source, gap.occurred_at = cause
            if apply:
                session.commit()
            else:
                session.rollback()
            gaps += found
    return gaps


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", default=True)
    mode.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)

    from app.core.config import Settings
    from app.db import session as db_session

    gaps = run(db_session.make_session_factory(Settings.current()), apply=args.apply)
    print("mailbox_id,address,provider,state,generation,action,rejected_by,rejected_at")
    for g in gaps:
        print(
            f"{g.mailbox_id},{g.address},{g.provider},{g.state},{g.generation},{g.action},"
            f"{g.source or 'no_event'},{g.occurred_at.isoformat() if g.occurred_at else ''}"
        )
    restore = sum(g.action == "RESTORE" for g in gaps)
    print(
        f"\n{'APPLIED' if args.apply else 'DRY RUN (nothing changed)'}: "
        f"listed={len(gaps)} {'restored' if args.apply else 'to_restore'}={restore}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
