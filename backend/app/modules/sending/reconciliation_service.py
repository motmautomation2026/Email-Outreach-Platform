from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session

from app.core.crypto import decrypt_credentials
from app.core.errors import AppError
from app.core.metrics import record_reconciliation
from app.modules.mailboxes.providers.base import ProviderCapability
from app.modules.mailboxes.providers.registry import ProviderRegistry
from app.modules.sending.repository import (
    SendingRepository,
    _safe_set_role,
    _safe_set_workspace,
)

logger = logging.getLogger(__name__)

# The re-check schedule lives in message_attempts.reconciliation_metadata: `state`
# (WAITING until `next_check_at`, or STOPPED), `check_count`, `lookup_result`. The
# scheduler runs every few seconds; without it every message was looked up, written
# and audited on every tick (I-105: 940,000 audit rows in four days).
# Lookups after 1, 2, 4 ... minutes, at most a day apart: about 3.5 days in all.
FIRST_RECHECK = timedelta(minutes=1)
MAX_RECHECK = timedelta(hours=24)
MAX_LOOKUPS = 14
# No usable credentials: nothing was looked up, so it does not count as a try.
CREDENTIALS_RECHECK = timedelta(hours=1)


def _recheck_delay(lookups_done: int) -> timedelta:
    return min(FIRST_RECHECK * (1 << (lookups_done - 1)), MAX_RECHECK)


class ReconciliationService:
    """Reconciles messages in UNKNOWN_OUTCOME status.

    Per MESSAGE_STATE_MACHINE.md and PROVIDER_ARCHITECTURE.md:
    1. Messages that landed in UNKNOWN_OUTCOME (due to provider timeouts, network
       disconnects during submission, or recovered worker crashes) must never be
       blindly retried.
    2. Where the provider supports message lookup by RFC Message-ID
       (e.g. Gmail via rfc822msgid query, Microsoft Graph via internetMessageId filter),
       we query the provider to determine if the message was accepted remotely.
    3. If verified sent: transition message to SENT and attempt to ACCEPTED with
       reconciliation evidence.
    4. If not found or unsupported by the protocol (e.g. standard SMTP): the message
       remains safely held in UNKNOWN_OUTCOME with auditable reconciliation metadata,
       preventing duplicate delivery. It is audited once. A message that cannot be
       looked up at all is never checked again; one that was not found is looked up
       with a growing delay, MAX_LOOKUPS times.
    """

    def __init__(self, session: Session) -> None:
        self.session = session
        self.repository = SendingRepository(session)

    def reconcile_unknown_messages(
        self,
        *,
        workspace_id: UUID | None = None,
        limit: int = 50,
        now: datetime | None = None,
    ) -> dict[str, int]:
        now = now or datetime.now(UTC)

        ws_clause = "AND m.workspace_id = :ws" if workspace_id else ""
        query_params: dict[str, Any] = {"limit": limit, "now": now}
        if workspace_id:
            query_params["ws"] = str(workspace_id)

        # Discovery spans every workspace, so it runs as app_scheduler, whose
        # read-only discovery policies on messages, mailboxes and
        # message_attempts (migrations 0011/0013) allow that; app_worker_send is
        # scoped to one workspace and would see no rows. No FOR UPDATE here:
        # every write below is done per row as app_worker_send inside that row's
        # workspace, guarded by status and version or by the schedule it read, so
        # concurrent runs cannot both apply a result.
        # An UNKNOWN_OUTCOME message always has its one UNKNOWN attempt (both are
        # written in one transaction), which also holds its re-check schedule.
        _safe_set_role(self.session, "app_scheduler")
        _safe_set_workspace(self.session, workspace_id)

        stmt = text(
            f"""
            SELECT m.id AS message_id, m.workspace_id, m.mailbox_id, m.rfc_message_id,
                   m.version, mb.provider, mb.current_connection_generation,
                   a.id AS attempt_id, a.reconciliation_metadata
            FROM public.messages m
            JOIN public.mailboxes mb
              ON mb.workspace_id = m.workspace_id AND mb.id = m.mailbox_id
            JOIN public.message_attempts a
              ON a.workspace_id = m.workspace_id
             AND a.message_id = m.id
             AND a.evidence_state = 'UNKNOWN'
            WHERE m.status = 'UNKNOWN_OUTCOME'
              AND a.reconciliation_metadata->>'state' IS DISTINCT FROM 'STOPPED'
              AND (a.reconciliation_metadata->>'next_check_at' IS NULL
                   OR CAST(a.reconciliation_metadata->>'next_check_at' AS timestamptz)
                      <= :now)
              {ws_clause}
            ORDER BY m.updated_at ASC
            LIMIT :limit
            """
        )

        rows = self.session.execute(stmt, query_params).mappings().all()
        if not rows:
            return {"reconciled_sent": 0, "pending": 0, "unsupported": 0}

        counts = {"reconciled_sent": 0, "pending": 0, "unsupported": 0}

        for row in rows:
            row_ws = UUID(str(row["workspace_id"]))
            row_mid = UUID(str(row["message_id"]))
            row_mbid = UUID(str(row["mailbox_id"]))
            attempt_id = UUID(str(row["attempt_id"]))
            meta: dict[str, Any] = dict(row["reconciliation_metadata"] or {})
            rfc_message_id = row["rfc_message_id"]
            expected_version = int(row["version"])
            provider_name = str(row["provider"])
            cred_gen = int(row["current_connection_generation"])

            _safe_set_role(self.session, "app_worker_send")
            _safe_set_workspace(self.session, row_ws)

            provider = ProviderRegistry.get(provider_name)
            if (
                ProviderCapability.LOOKUP_MESSAGE not in provider.capabilities
                or not rfc_message_id
            ):
                # Protocol does not support RFC Message-ID lookup (e.g. SMTP)
                counts["unsupported"] += 1
                record_reconciliation(provider_name, "unsupported")
                result = (
                    "no_message_id"
                    if ProviderCapability.LOOKUP_MESSAGE in provider.capabilities
                    else "unsupported_by_protocol"
                )
                if (
                    self._schedule(row_ws, attempt_id, meta, now, result, stop=True)
                    and "lookup_result" not in meta
                ):
                    self.repository.record_audit_event(
                        workspace_id=row_ws,
                        action="message.reconciliation_unsupported",
                        target_id=row_mid,
                        after_state={"provider": provider_name},
                        reason=(
                            "missing_message_id"
                            if result == "no_message_id"
                            else "protocol_lacks_message_lookup"
                        ),
                    )
                self.session.commit()
                continue

            # Load credentials
            conn = self.repository.get_mailbox_connection(
                workspace_id=row_ws,
                mailbox_id=row_mbid,
                generation=cred_gen,
            )
            if not conn or not conn["credential_ciphertext"]:
                logger.warning(
                    "Cannot reconcile message %s: mailbox credentials unavailable",
                    row_mid,
                )
                self._schedule(row_ws, attempt_id, meta, now, None)
                counts["pending"] += 1
                record_reconciliation(provider_name, "pending")
                self.session.commit()
                continue

            try:
                creds = decrypt_credentials(
                    conn["credential_ciphertext"],
                    conn["nonce"],
                    row_ws,
                    row_mbid,
                    provider_name,
                    conn["encryption_key_id"],
                )
                credential: dict[str, Any] = dict(creds)
                if conn.get("protected_config"):
                    credential.update(conn["protected_config"])
            except AppError:
                logger.warning(
                    "Cannot reconcile message %s: failed to decrypt credentials",
                    row_mid,
                )
                self._schedule(row_ws, attempt_id, meta, now, None)
                counts["pending"] += 1
                record_reconciliation(provider_name, "pending")
                self.session.commit()
                continue

            # Execute lookup via provider adapter
            try:
                lookup_res = provider.lookup_message(credential, rfc_message_id)
            except Exception as exc:  # noqa: BLE001
                logger.error(
                    "Provider lookup_message error during reconciliation of %s: %s",
                    row_mid,
                    exc,
                )
                lookup_res = None

            if lookup_res is not None and lookup_res.status == "ACCEPTED":
                # Message was confirmed sent by provider!
                accepted_at = lookup_res.accepted_at or now
                provider_msg_id = lookup_res.provider_message_id
                provider_thread_id = lookup_res.provider_thread_id

                reconcile_meta = {
                    "reconciled_at": now.isoformat(),
                    "result": "accepted",
                    "provider_message_id": provider_msg_id,
                }

                self.session.execute(
                    text(
                        """
                        UPDATE public.message_attempts
                        SET evidence_state = 'ACCEPTED',
                            completed_at = :accepted_at,
                            provider_message_ref = :provider_msg_id,
                            provider_thread_ref = :provider_thread_id,
                            provider_request_id = :provider_request_id,
                            reconciliation_metadata = :meta
                        WHERE workspace_id = :ws AND id = :attempt_id
                        """
                    ),
                    {
                        "ws": str(row_ws),
                        "attempt_id": str(attempt_id),
                        "accepted_at": accepted_at,
                        "provider_msg_id": provider_msg_id,
                        "provider_thread_id": provider_thread_id,
                        "provider_request_id": rfc_message_id,
                        "meta": json.dumps(reconcile_meta),
                    },
                )

                self.session.execute(
                    text(
                        """
                        UPDATE public.messages
                        SET status = 'SENT',
                            accepted_at = :accepted_at,
                            provider_message_id =
                                COALESCE(:provider_msg_id, provider_message_id),
                            version = version + 1
                        WHERE workspace_id = :ws
                          AND id = :mid
                          AND status = 'UNKNOWN_OUTCOME'
                          AND version = :expected_version
                        """
                    ),
                    {
                        "ws": str(row_ws),
                        "mid": str(row_mid),
                        "accepted_at": accepted_at,
                        "provider_msg_id": provider_msg_id,
                        "expected_version": expected_version,
                    },
                )

                self.repository.record_audit_event(
                    workspace_id=row_ws,
                    action="message.reconciled_accepted",
                    target_id=row_mid,
                    after_state={
                        "status": "SENT",
                        "provider_message_id": provider_msg_id,
                    },
                    reason=None,
                )
                counts["reconciled_sent"] += 1
                record_reconciliation(provider_name, "accepted")
                logger.info(
                    "Reconciled message %s to SENT via provider lookup",
                    row_mid,
                )
            else:
                # Not found remotely (yet) or lookup inconclusive: keep UNKNOWN_OUTCOME
                if (
                    self._schedule(row_ws, attempt_id, meta, now, "not_found")
                    and "lookup_result" not in meta
                ):
                    self.repository.record_audit_event(
                        workspace_id=row_ws,
                        action="message.reconciliation_checked",
                        target_id=row_mid,
                        after_state={"lookup_result": "not_found"},
                        reason="not_found_on_provider",
                    )
                counts["pending"] += 1
                record_reconciliation(provider_name, "pending")

            self.session.commit()

        return counts

    def _schedule(
        self,
        workspace_id: UUID,
        attempt_id: UUID,
        meta: dict[str, Any],
        now: datetime,
        lookup_result: str | None,
        *,
        stop: bool = False,
    ) -> bool:
        """Record this check and when (or whether) the next one is. `lookup_result`
        None: nothing could be looked up. Joins the caller's transaction. False when
        a concurrent run or a late send result changed the attempt first; the caller
        then audits nothing.

        `lookup_result` in the metadata also means "already audited", including for
        the messages the code before I-105 checked."""
        # Before I-105 check_count grew on every tick; it only counts with a state.
        checks = int(meta.get("check_count", 0)) if "state" in meta else 0
        updated = {**meta, "last_checked_at": now.isoformat(), "check_count": checks}
        updated.pop("next_check_at", None)
        delay = CREDENTIALS_RECHECK
        if lookup_result is not None:
            updated["lookup_result"] = lookup_result
            if not stop:
                checks += 1
                updated["check_count"] = checks
                stop = checks >= MAX_LOOKUPS
                delay = _recheck_delay(checks)
        updated["state"] = "STOPPED" if stop else "WAITING"
        if not stop:
            updated["next_check_at"] = (now + delay).isoformat()

        _safe_set_role(self.session, "app_worker_send")
        _safe_set_workspace(self.session, workspace_id)
        result = cast(
            CursorResult[Any],
            self.session.execute(
                text(
                    """
                    UPDATE public.message_attempts
                    SET reconciliation_metadata = CAST(:meta AS jsonb)
                    WHERE workspace_id = :ws AND id = :attempt_id
                      AND evidence_state = 'UNKNOWN'
                      AND reconciliation_metadata = CAST(:read AS jsonb)
                    """
                ),
                {
                    "ws": str(workspace_id),
                    "attempt_id": str(attempt_id),
                    "meta": json.dumps(updated),
                    "read": json.dumps(meta),
                },
            ),
        )
        if stop and result.rowcount:
            logger.warning(
                "RECONCILIATION_STOPPED attempt=%s result=%s checks=%d",
                attempt_id,
                lookup_result,
                checks,
            )
        return bool(result.rowcount)
