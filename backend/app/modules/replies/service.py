from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.crypto import decrypt_credentials, encrypt_credentials
from app.core.errors import AppError
from app.core.metrics import (
    record_auth_failure,
    record_campaign_stopped_by_reply,
    record_future_message_cancelled_by_reply,
    record_inbound_message_deduplicated,
    record_reply_matched,
    record_reply_sync_messages_discovered,
    record_reply_sync_run,
    record_sync_resync_triggered,
)
from app.db.context import enter_worker_scope
from app.modules.events.bounce_service import BounceResult, BounceService
from app.modules.events.repository import EventRepository
from app.modules.mailboxes.providers.base import (
    EmailProvider,
    ProviderCapability,
)
from app.modules.mailboxes.providers.gmail import GmailProvider
from app.modules.mailboxes.providers.microsoft import MicrosoftGraphProvider
from app.modules.mailboxes.providers.smtp import SmtpProvider
from app.modules.mailboxes.reconnect import mark_reconnect_required
from app.modules.mailboxes.reply_capability import (
    ReplySyncStatus,
    reply_sync_status,
)
from app.modules.replies.dsn import is_delivery_notice
from app.modules.replies.matcher import ReplyMatcher
from app.modules.replies.normalizer import normalize_inbound_message
from app.modules.replies.repository import ReplyRepository
from app.modules.replies.schemas import (
    InboundClassification,
    MailboxSyncResult,
    NormalizedInboundMessage,
    PendingMessage,
    ReplyMatchCandidate,
    ReplyMatchResult,
    SyncCheckpoint,
)
from app.modules.safety.evaluator import MailboxSafetyEvaluator

logger = logging.getLogger(__name__)

CREDENTIAL_REFRESH_SAFETY_MARGIN = timedelta(minutes=5)
# How long a mailbox that cannot sync (no read scope, no IMAP) is parked.
_PARKED_RETRY_SECONDS = 3600
_BACKOFF_BASE_SECONDS = 60
# How long the header ids of a message that may still match are kept (I-110).
PENDING_RETENTION = timedelta(days=7)
# They share mailbox_sync_states.cursor_data (32 KB) with the provider cursor.
_PENDING_MAX_BYTES = 16_000
_PENDING_MAX_HEADER_IDS = 10
_NOT_HUMAN = (
    InboundClassification.OUT_OF_OFFICE.value,
    InboundClassification.AUTOMATED.value,
)


@dataclass
class _Counts:
    persisted: int = 0
    deduplicated: int = 0
    matched: int = 0
    pending: int = 0
    stopped_enrollments: int = 0
    cancelled_messages: int = 0
    bounces: int = 0
    not_replies: int = 0


def _remember(checkpoint: SyncCheckpoint, message: PendingMessage) -> None:
    """Keep a pending message in the checkpoint, dropping the oldest ones when they
    outgrow their share of it."""
    checkpoint.pending = [
        p
        for p in checkpoint.pending
        if p.provider_message_id != message.provider_message_id
    ] + [message]
    while sum(len(p.model_dump_json()) for p in checkpoint.pending) > _PENDING_MAX_BYTES:
        dropped = checkpoint.pending.pop(0)
        logger.warning("reply_sync_pending_dropped since=%s", dropped.since.isoformat())


def _safe_error_summary(exc: BaseException) -> str:
    """Error text that cannot carry email content.

    A SQLAlchemy error string embeds the failing statement AND its bound
    parameters (subject, body, addresses of the message being stored), which
    must never reach logs or task results. Only the driver's first message
    line is kept.
    """
    if isinstance(exc, SQLAlchemyError):
        original = getattr(exc, "orig", None) or exc
        first_line = str(original).splitlines()[0] if str(original) else ""
        return f"{type(exc).__name__}/{type(original).__name__}: {first_line}"[:300]
    return f"{type(exc).__name__}: {getattr(exc, 'message', str(exc))}"[:300]


def _retry_delay_seconds(failure_count: int, max_backoff_seconds: int) -> int:
    """Exponential backoff: 2 min, 4 min, 8 min ... capped."""
    delay = _BACKOFF_BASE_SECONDS * (2 ** min(failure_count, 12))
    return int(min(max_backoff_seconds, delay))


class ReplySyncService:
    """Orchestrates inbound reply synchronization, provider delta tracking,
    conservative correlation, and campaign safety enforcement.
    """

    def __init__(
        self,
        session: Session,
        providers: dict[str, EmailProvider] | None = None,
    ) -> None:
        self.session = session
        self.repository = ReplyRepository(session)
        self._credential_generation = 0
        self.providers: dict[str, EmailProvider] = providers or {
            "GMAIL": GmailProvider(),
            "MICROSOFT": MicrosoftGraphProvider(),
            "SMTP": SmtpProvider(),
        }

    def ensure_sync_states(self, *, limit: int = 50) -> int:
        """Create (or re-arm) the sync state that makes the scheduler dispatch
        reply sync for connected mailboxes. Idempotent; safe every scheduler
        tick. Without a sync state row a mailbox is never synchronized.
        """
        candidates = self.repository.discover_mailboxes_needing_sync_state(limit=limit)
        for row in candidates:
            workspace_id = UUID(str(row["workspace_id"]))
            mailbox_id = UUID(str(row["mailbox_id"]))
            generation = int(row["current_connection_generation"])
            if row["sync_state_id"] is None:
                self.repository.ensure_sync_state(
                    workspace_id=workspace_id,
                    mailbox_id=mailbox_id,
                    connection_generation=generation,
                )
            else:
                self.repository.rearm_sync_state(
                    workspace_id=workspace_id,
                    mailbox_id=mailbox_id,
                    connection_generation=generation,
                )
            self.session.commit()
            logger.info(
                "reply_sync_state_ensured",
                extra={
                    "workspace_id": str(workspace_id),
                    "mailbox_id": str(mailbox_id),
                    "provider": row["provider"],
                    "rearmed": row["sync_state_id"] is not None,
                },
            )
        return len(candidates)

    def _protect_mailbox(
        self, workspace_id: UUID, mailbox_id: UUID, log_ctx: dict[str, Any]
    ) -> None:
        """Hold the mailbox if its bounce rate has become critical.

        Bounces are found by this sync, so this is the moment to look. A failure
        here must never fail or retry the reply sync it follows (the sync already
        committed), but it is logged loudly: a mailbox that cannot be checked is
        a mailbox that is not being protected.
        """
        try:
            MailboxSafetyEvaluator(self.session).evaluate(
                workspace_id=workspace_id, mailbox_id=mailbox_id
            )
            self.session.commit()
        except Exception:
            self.session.rollback()
            logger.exception("mailbox_safety_evaluation_failed", extra=log_ctx)

    def sync_mailbox(
        self,
        *,
        workspace_id: UUID,
        mailbox_id: UUID,
        lease_owner: str = "worker-sync",
        max_pages: int = 10,
        lease_duration_seconds: int = 120,
        sync_interval_seconds: int = 300,
    ) -> MailboxSyncResult:
        """Execute incremental reply synchronization for a single connected mailbox."""
        log_ctx: dict[str, Any] = {
            "workspace_id": str(workspace_id),
            "mailbox_id": str(mailbox_id),
        }
        mailbox = self.repository.get_mailbox_for_sync(
            workspace_id=workspace_id,
            mailbox_id=mailbox_id,
        )
        if not mailbox:
            logger.warning("reply_sync_mailbox_not_found", extra=log_ctx)
            return MailboxSyncResult(
                mailbox_id=mailbox_id,
                workspace_id=workspace_id,
                status="NOT_FOUND",
                error="Mailbox not found",
            )

        provider_name = (mailbox["provider"] or "").upper()
        log_ctx["provider"] = provider_name
        provider = self.providers.get(provider_name)

        if mailbox["connection_state"] != "CONNECTED":
            # Parked until a new connection generation re-arms it.
            self.repository.mark_sync_unavailable(
                workspace_id=workspace_id, mailbox_id=mailbox_id
            )
            self.session.commit()
            logger.info(
                "reply_sync_skipped",
                extra={**log_ctx, "reason": "not_connected", "state": mailbox["connection_state"]},
            )
            return MailboxSyncResult(
                mailbox_id=mailbox_id,
                workspace_id=workspace_id,
                status="NOT_CONNECTED",
                error=f"Mailbox state is {mailbox['connection_state']}",
            )

        connection_generation = mailbox["current_connection_generation"]
        eligibility = self._reply_sync_eligibility(
            workspace_id=workspace_id,
            mailbox_id=mailbox_id,
            provider_name=provider_name,
            provider=provider,
            generation=connection_generation,
        )
        if eligibility is not ReplySyncStatus.ENABLED:
            self.repository.ensure_sync_state(
                workspace_id=workspace_id,
                mailbox_id=mailbox_id,
                connection_generation=connection_generation,
            )
            self.repository.mark_sync_unavailable(
                workspace_id=workspace_id, mailbox_id=mailbox_id
            )
            self.session.commit()
            logger.warning(
                "reply_sync_unavailable",
                extra={**log_ctx, "reason": eligibility.value},
            )
            record_reply_sync_run(provider_name, "unavailable")
            return MailboxSyncResult(
                mailbox_id=mailbox_id,
                workspace_id=workspace_id,
                status="UNAVAILABLE",
                error=eligibility.value,
            )
        assert provider is not None  # ENABLED implies a known provider

        # Ensure sync state exists
        sync_state = self.repository.ensure_sync_state(
            workspace_id=workspace_id,
            mailbox_id=mailbox_id,
            connection_generation=connection_generation,
        )
        self.session.commit()

        # Acquire distributed lease
        lease = self.repository.acquire_sync_lease(
            workspace_id=workspace_id,
            mailbox_id=mailbox_id,
            lease_owner=lease_owner,
            lease_duration_seconds=lease_duration_seconds,
        )
        self.session.commit()

        if not lease:
            logger.debug("reply_sync_lease_held", extra=log_ctx)
            return MailboxSyncResult(
                mailbox_id=mailbox_id,
                workspace_id=workspace_id,
                status="LOCKED",
                error="Sync lease held by another worker",
            )

        # Execute sync under lease. The generation whose credential is in use;
        # a token refresh during the run moves it forward.
        self._credential_generation = connection_generation
        try:
            result = self._execute_sync(
                workspace_id=workspace_id,
                mailbox_id=mailbox_id,
                mailbox_address=(mailbox.get("original_address") or "").strip().lower(),
                connection_generation=connection_generation,
                provider_name=provider_name,
                provider=provider,
                sync_state=lease,
                lease_owner=lease_owner,
                max_pages=max_pages,
                sync_interval_seconds=sync_interval_seconds,
            )
            record_reply_sync_run(provider_name, result.status)
            self._protect_mailbox(workspace_id, mailbox_id, log_ctx)
            return result
        except Exception as e:
            self.session.rollback()
            if isinstance(e, AppError) and e.code == "auth_failure":
                try:
                    parked = self._require_reconnect(
                        workspace_id=workspace_id,
                        mailbox_id=mailbox_id,
                        mailbox_address=(mailbox.get("original_address") or "").strip(),
                        provider_name=provider_name,
                        log_ctx=log_ctx,
                    )
                except Exception:
                    # Never lose the lease release below over the bookkeeping.
                    self.session.rollback()
                    logger.exception("reply_sync_reconnect_marking_failed", extra=log_ctx)
                    parked = None
                if parked is not None:
                    return parked
            failures = int(sync_state.get("failure_count") or 0) + 1
            delay = _retry_delay_seconds(
                failures, Settings.current().reply_sync_max_backoff_seconds
            )
            retry_at = datetime.now(UTC) + timedelta(seconds=delay)
            # Structured, and free of message content: enough to tell which
            # mailbox failed, on which provider, why, and when it will retry.
            logger.error(
                "reply_sync_failed",
                extra={
                    **log_ctx,
                    "error_class": type(e).__name__,
                    "error_code": getattr(e, "code", None),
                    "failure_count": failures,
                    "will_retry": True,
                    "retry_at": retry_at.isoformat(),
                    "error": _safe_error_summary(e),
                },
                # Tracebacks of database errors contain bound parameters.
                exc_info=not isinstance(e, SQLAlchemyError),
            )
            self.repository.release_sync_lease(
                workspace_id=workspace_id,
                mailbox_id=mailbox_id,
                lease_owner=lease_owner,
                next_due_at=retry_at,
                failure=True,
            )
            self.session.commit()
            record_reply_sync_run(provider_name, "error")
            return MailboxSyncResult(
                mailbox_id=mailbox_id,
                workspace_id=workspace_id,
                status="ERROR",
                error=_safe_error_summary(e),
            )

    def _require_reconnect(
        self,
        *,
        workspace_id: UUID,
        mailbox_id: UUID,
        mailbox_address: str,
        provider_name: str,
        log_ctx: dict[str, Any],
    ) -> MailboxSyncResult | None:
        """I-80: the provider rejected the stored credentials (revoked or
        expired refresh token, 401, IMAP login refused). Retrying cannot help,
        so the mailbox goes to RECONNECT_REQUIRED like the send path does, sync
        is parked until a reconnect re-arms it, and the mailbox's managers get
        one notification. Returns None when the connection changed meanwhile
        (reconnected or rotated), so the caller falls back to a normal retry."""
        generation = self._credential_generation
        if not mark_reconnect_required(
            self.session,
            role="app_worker_sync",
            workspace_id=workspace_id,
            mailbox_id=mailbox_id,
            generation=generation,
            provider=provider_name,
            source="reply_sync",
            mailbox_label=mailbox_address,
        ):
            return None
        self.repository.mark_sync_unavailable(
            workspace_id=workspace_id, mailbox_id=mailbox_id
        )
        self.session.commit()
        record_auth_failure(provider_name)
        record_reply_sync_run(provider_name, "reconnect_required")
        logger.warning(
            "reply_sync_reconnect_required",
            extra={**log_ctx, "generation": generation},
        )
        return MailboxSyncResult(
            mailbox_id=mailbox_id,
            workspace_id=workspace_id,
            status="RECONNECT_REQUIRED",
            error="Mailbox authorization was rejected; reconnect required",
        )

    def _reply_sync_eligibility(
        self,
        *,
        workspace_id: UUID,
        mailbox_id: UUID,
        provider_name: str,
        provider: EmailProvider | None,
        generation: int,
    ) -> ReplySyncStatus:
        """Can this mailbox's stored connection actually read inbound mail?

        Checked before any provider call so a mailbox connected without the read
        scope (or an SMTP mailbox with no IMAP settings) is parked with a clear
        reason instead of failing with 403s or provider errors every run.
        """
        if provider is None or ProviderCapability.REPLY_SYNC not in provider.capabilities:
            return ReplySyncStatus.UNSUPPORTED
        conn = self.repository.get_mailbox_connection(
            workspace_id=workspace_id, mailbox_id=mailbox_id, generation=generation
        )
        if not conn:
            return ReplySyncStatus.RECONNECT_REQUIRED
        return reply_sync_status(
            provider_name, conn.get("granted_scopes"), conn.get("protected_config")
        )

    def _execute_sync(
        self,
        *,
        workspace_id: UUID,
        mailbox_id: UUID,
        mailbox_address: str,
        connection_generation: int,
        provider_name: str,
        provider: EmailProvider,
        sync_state: dict[str, Any],
        lease_owner: str,
        max_pages: int,
        sync_interval_seconds: int,
    ) -> MailboxSyncResult:
        now = datetime.now(UTC)
        log_ctx = {
            "workspace_id": str(workspace_id),
            "mailbox_id": str(mailbox_id),
            "provider": provider_name,
        }
        # Use the mailbox's CURRENT connection generation, not the one stored on
        # the sync state: the send worker rotates generations whenever it
        # refreshes a token, and a stale generation would make this run's own
        # token refresh collide with an existing one.
        credential, cred_gen = self._load_and_refresh_credential(
            workspace_id=workspace_id,
            mailbox_id=mailbox_id,
            provider_name=provider_name,
            provider=provider,
            credential_generation=connection_generation,
        )

        # Parse checkpoint
        was_resync = sync_state.get("status") == "RESYNC_REQUIRED"
        checkpoint = self._load_checkpoint(
            provider_name=provider_name,
            cursor_data=sync_state.get("cursor_data"),
            is_resync=was_resync,
        )

        discovered = 0
        counts = _Counts()
        pages_processed = 0
        finished = False

        while pages_processed < max_pages:
            page_result = provider.sync_inbound_messages(
                credential=credential,
                cursor=checkpoint.confirmed_cursor,
                page_size=50,
            )

            # Check if resync was triggered by provider (e.g. 404/410 cursor expiration)
            if page_result.resync_required:
                logger.warning("reply_sync_resync_required", extra=log_ctx)
                self.repository.mark_resync_required(
                    workspace_id=workspace_id,
                    mailbox_id=mailbox_id,
                )
                # Unique per event so a later resync is held again, and
                # released together once a full resync completes.
                self.repository.insert_safety_hold(
                    workspace_id=workspace_id,
                    mailbox_id=mailbox_id,
                    source_identity=f"resync:{mailbox_id}:{int(now.timestamp())}",
                    reason="Provider checkpoint expired; resync required",
                )
                self.repository.release_sync_lease(
                    workspace_id=workspace_id,
                    mailbox_id=mailbox_id,
                    lease_owner=lease_owner,
                    next_due_at=now,
                )
                self.session.commit()
                record_sync_resync_triggered(provider_name)
                return MailboxSyncResult(
                    mailbox_id=mailbox_id,
                    workspace_id=workspace_id,
                    status="RESYNC_REQUIRED",
                    resync_required=True,
                )

            if page_result.retry_after_seconds and page_result.retry_after_seconds > 0:
                logger.warning(
                    "reply_sync_rate_limited",
                    extra={**log_ctx, "retry_after_seconds": page_result.retry_after_seconds},
                )
                next_due = now + timedelta(seconds=page_result.retry_after_seconds)
                self.repository.release_sync_lease(
                    workspace_id=workspace_id,
                    mailbox_id=mailbox_id,
                    lease_owner=lease_owner,
                    next_due_at=next_due,
                    failure=False,
                )
                self.session.commit()
                return MailboxSyncResult(
                    mailbox_id=mailbox_id,
                    workspace_id=workspace_id,
                    status="RATE_LIMITED",
                    messages_discovered=discovered,
                    messages_persisted=counts.persisted,
                    messages_deduplicated=counts.deduplicated,
                    replies_matched=counts.matched,
                    replies_unresolved=counts.pending,
                    enrollments_stopped=counts.stopped_enrollments,
                    future_messages_cancelled=counts.cancelled_messages,
                )

            page_messages = page_result.messages
            discovered += len(page_messages)
            record_reply_sync_messages_discovered(provider_name, len(page_messages))

            # Asked after the page was read: any email these messages answer had
            # already left, so it is recorded by now or counted here.
            may_match_later = bool(page_messages) and (
                self.repository.has_unidentified_sends(
                    workspace_id=workspace_id,
                    mailbox_id=mailbox_id,
                    since=now - PENDING_RETENTION,
                )
            )
            for raw_msg in page_messages:
                pending = self._ingest(
                    normalize_inbound_message(raw_msg, provider=provider_name),
                    workspace_id=workspace_id,
                    mailbox_id=mailbox_id,
                    mailbox_address=mailbox_address,
                    provider_name=provider_name,
                    connection_generation=cred_gen,
                    counts=counts,
                )
                if pending is not None and may_match_later:
                    counts.pending += 1
                    _remember(checkpoint, pending)

            # Update checkpoint state
            if page_result.next_cursor:
                checkpoint.confirmed_cursor = page_result.next_cursor
            checkpoint.pending_page_token = page_result.next_page_token
            checkpoint.last_sync_at = datetime.now(UTC).isoformat()

            new_status = "CURRENT" if not page_result.has_more else "LAGGING"
            self.repository.advance_sync_checkpoint(
                workspace_id=workspace_id,
                mailbox_id=mailbox_id,
                cursor_data=checkpoint.model_dump_json(),
                status=new_status,
            )
            self.session.commit()
            pages_processed += 1

            if not page_result.has_more:
                finished = True
                break

        if finished:
            # The whole traversal is done: a resync hold can now be released,
            # and replies that arrived before their send was recorded are
            # matched now that identifiers exist.
            released = self.repository.resolve_resync_holds(
                workspace_id=workspace_id, mailbox_id=mailbox_id
            )
            reconciled = self.reconcile_unresolved_inbound_messages(
                workspace_id=workspace_id, mailbox_id=mailbox_id
            )
            if checkpoint.pending:
                self._retry_pending(
                    checkpoint,
                    provider=provider,
                    credential=credential,
                    workspace_id=workspace_id,
                    mailbox_id=mailbox_id,
                    mailbox_address=mailbox_address,
                    provider_name=provider_name,
                    connection_generation=cred_gen,
                    counts=counts,
                )
            elif released or reconciled:
                self.session.commit()

        # Release lease and schedule next sync run
        next_due = datetime.now(UTC) + timedelta(
            seconds=sync_interval_seconds if finished else 5
        )
        self.repository.release_sync_lease(
            workspace_id=workspace_id,
            mailbox_id=mailbox_id,
            lease_owner=lease_owner,
            next_due_at=next_due,
            failure=False,
        )
        self.session.commit()

        logger.info(
            "reply_sync_run_completed",
            extra={
                **log_ctx,
                "discovered": discovered,
                "persisted": counts.persisted,
                "deduplicated": counts.deduplicated,
                "matched": counts.matched,
                "pending": counts.pending,
                "bounces": counts.bounces,
                "skipped_not_replies": counts.not_replies,
                "enrollments_stopped": counts.stopped_enrollments,
                "pages": pages_processed,
                "complete": finished,
            },
        )
        return MailboxSyncResult(
            mailbox_id=mailbox_id,
            workspace_id=workspace_id,
            status="CURRENT" if finished else "LAGGING",
            messages_discovered=discovered,
            messages_persisted=counts.persisted,
            messages_deduplicated=counts.deduplicated,
            replies_matched=counts.matched,
            replies_unresolved=counts.pending,
            enrollments_stopped=counts.stopped_enrollments,
            future_messages_cancelled=counts.cancelled_messages,
            resync_required=False,
        )

    def _ingest(
        self,
        normalized: NormalizedInboundMessage,
        *,
        workspace_id: UUID,
        mailbox_id: UUID,
        mailbox_address: str,
        provider_name: str,
        connection_generation: int,
        counts: _Counts,
    ) -> PendingMessage | None:
        """Store and apply one inbound message if it answers an email Outly sent, or
        apply it if it is a bounce. Anything else is not stored at all; if it quotes
        an unknown Message-ID, its header ids are returned (the caller decides
        whether they can still match). The caller commits."""
        # Our own copy of a sent message is never an inbound reply.
        if mailbox_address and normalized.from_address == mailbox_address:
            return None

        # Delivery-status notifications are bounce evidence, not replies.
        if (
            normalized.classification == InboundClassification.BOUNCE.value
            and normalized.delivery_report is not None
        ):
            self.record_bounce(
                workspace_id=workspace_id, mailbox_id=mailbox_id, normalized=normalized
            )
            counts.bounces += 1
            return None

        rfc_ids = list(normalized.references)
        if normalized.in_reply_to:
            rfc_ids.insert(0, normalized.in_reply_to)
        match_result = ReplyMatcher.match(
            normalized,
            self.repository.load_outbound_candidates(
                workspace_id=workspace_id,
                mailbox_id=mailbox_id,
                rfc_message_ids=rfc_ids,
                sender_address=normalized.from_address,
                provider_thread_id=normalized.provider_thread_id,
            ),
        )
        if not self._answers_us(match_result, workspace_id, mailbox_id, rfc_ids):
            counts.not_replies += 1
            if not rfc_ids:
                return None
            return PendingMessage(
                provider_message_id=normalized.provider_message_id,
                # The nearest ancestors: In-Reply-To, then the end of References.
                header_ids=list(
                    dict.fromkeys([rfc_ids[0], *reversed(rfc_ids)])
                )[:_PENDING_MAX_HEADER_IDS],
                since=datetime.now(UTC),
            )

        if self.repository.find_inbound_message(
            workspace_id=workspace_id,
            mailbox_id=mailbox_id,
            provider_message_id=normalized.provider_message_id,
            rfc_message_id=normalized.rfc_message_id,
        ):
            counts.deduplicated += 1
            record_inbound_message_deduplicated(provider_name)
            return None

        conv_id = self.repository.find_or_create_conversation(
            workspace_id=workspace_id,
            mailbox_id=mailbox_id,
            provider_thread_id=normalized.provider_thread_id,
            local_anchor_id=normalized.rfc_message_id or normalized.provider_message_id,
            campaign_summary_id=None,
            activity_at=normalized.received_at,
        )
        inbound_id, is_duplicate = self.repository.insert_inbound_message(
            workspace_id=workspace_id,
            mailbox_id=mailbox_id,
            conversation_id=conv_id,
            connection_generation=connection_generation,
            inbound=normalized,
            association_status="MATCHED",
        )
        if is_duplicate or not inbound_id:
            counts.deduplicated += 1
            record_inbound_message_deduplicated(provider_name)
            return None
        counts.persisted += 1

        matched = match_result.matched_candidate
        if matched is None:
            # An answer to us, but to which lead is unclear: candidates only.
            for candidate in match_result.candidates:
                self.repository.insert_outreach_link(
                    workspace_id=workspace_id,
                    mailbox_id=mailbox_id,
                    inbound_message_id=inbound_id,
                    outbound_message_id=candidate.outbound_message_id,
                    campaign_id=candidate.campaign_id,
                    enrollment_id=candidate.enrollment_id,
                    evidence_type=candidate.evidence_type,
                    confidence=candidate.confidence,
                    status="CANDIDATE",
                )
            return None

        counts.matched += 1
        record_reply_matched(matched.evidence_type, matched.confidence)
        stopped, cancelled = self._apply_match(
            matched,
            workspace_id=workspace_id,
            mailbox_id=mailbox_id,
            inbound_id=inbound_id,
            normalized=normalized,
        )
        counts.stopped_enrollments += stopped
        counts.cancelled_messages += cancelled
        if stopped > 0:
            record_campaign_stopped_by_reply()
        if cancelled > 0:
            record_future_message_cancelled_by_reply(cancelled)
        return None

    def _answers_us(
        self,
        match_result: ReplyMatchResult,
        workspace_id: UUID,
        mailbox_id: UUID,
        rfc_ids: list[str],
    ) -> bool:
        """An answer to an email Outly sent: matched to a lead, ambiguous between
        several of our emails, or quoting a Send-test email."""
        return bool(
            match_result.matched_candidate
            or match_result.candidates
            or self.repository.references_controlled_test(
                workspace_id=workspace_id,
                mailbox_id=mailbox_id,
                rfc_message_ids=rfc_ids,
            )
        )

    def _apply_match(
        self,
        matched: ReplyMatchCandidate,
        *,
        workspace_id: UUID,
        mailbox_id: UUID,
        inbound_id: UUID,
        normalized: NormalizedInboundMessage,
    ) -> tuple[int, int]:
        """Link the reply to its email; a human one stops the sequence. Returns
        (enrollments stopped, messages cancelled)."""
        self.repository.insert_outreach_link(
            workspace_id=workspace_id,
            mailbox_id=mailbox_id,
            inbound_message_id=inbound_id,
            outbound_message_id=matched.outbound_message_id,
            campaign_id=matched.campaign_id,
            enrollment_id=matched.enrollment_id,
            evidence_type=matched.evidence_type,
            confidence=matched.confidence,
            status="CONFIRMED",
            matched_at=datetime.now(UTC),
        )
        if not matched.stops_sequence or normalized.classification in _NOT_HUMAN:
            return 0, 0
        return self.repository.record_reply_outcome_and_stop_campaign(
            workspace_id=workspace_id,
            enrollment_id=matched.enrollment_id,
            campaign_id=matched.campaign_id,
            inbound_message_id=inbound_id,
            provider_message_id=normalized.provider_message_id,
            occurred_at=normalized.received_at,
        )

    def _retry_pending(
        self,
        checkpoint: SyncCheckpoint,
        *,
        provider: EmailProvider,
        credential: dict[str, Any],
        workspace_id: UUID,
        mailbox_id: UUID,
        mailbox_address: str,
        provider_name: str,
        connection_generation: int,
        counts: _Counts,
    ) -> None:
        """Read again, in full, the pending messages whose header ids are ours by
        now, and drop those older than PENDING_RETENTION. Commits."""
        oldest = datetime.now(UTC) - PENDING_RETENTION
        keep: list[PendingMessage] = []
        for item in checkpoint.pending:
            if item.since < oldest:
                continue
            ours = self.repository.load_outbound_candidates(
                workspace_id=workspace_id,
                mailbox_id=mailbox_id,
                rfc_message_ids=item.header_ids,
                sender_address="",
                limit=1,
            ) or self.repository.references_controlled_test(
                workspace_id=workspace_id,
                mailbox_id=mailbox_id,
                rfc_message_ids=item.header_ids,
            )
            if not ours:
                keep.append(item)
                continue
            try:
                raw = provider.fetch_inbound_message(credential, item.provider_message_id)
            except AppError as exc:
                logger.warning(
                    "reply_sync_pending_fetch_failed mailbox=%s code=%s",
                    mailbox_id,
                    exc.code,
                )
                keep.append(item)
                continue
            if raw is not None:
                self._ingest(
                    normalize_inbound_message(raw, provider=provider_name),
                    workspace_id=workspace_id,
                    mailbox_id=mailbox_id,
                    mailbox_address=mailbox_address,
                    provider_name=provider_name,
                    connection_generation=connection_generation,
                    counts=counts,
                )
        checkpoint.pending = keep
        self.repository.advance_sync_checkpoint(
            workspace_id=workspace_id,
            mailbox_id=mailbox_id,
            cursor_data=checkpoint.model_dump_json(),
            status="CURRENT",
        )
        self.session.commit()

    def record_bounce(
        self,
        *,
        workspace_id: UUID,
        mailbox_id: UUID,
        normalized: NormalizedInboundMessage,
    ) -> BounceResult | None:
        """Apply a delivery-status notification found in the mailbox.

        Runs under the event worker role (it suppresses addresses and cancels
        sends, which the sync role may not), inside this page's transaction, so
        the bounce commits or replays together with the page checkpoint. None when
        an earlier read of the same notification already applied it.
        """
        report = normalized.delivery_report
        assert report is not None
        enter_worker_scope(
            self.session, workspace_id=workspace_id, role_name="app_worker_general"
        )
        events = EventRepository(self.session)
        source_key = f"dsn:{mailbox_id}:{normalized.provider_message_id}"[:200]
        if events.bounce_already_applied(workspace_id=workspace_id, source_key=source_key):
            return None
        return BounceService(events).record(
            workspace_id=workspace_id,
            recipient_email=report.failed_recipient,
            bounce_type=report.bounce_type,
            source="DSN",
            source_key=source_key,
            occurred_at=normalized.received_at,
            mailbox_id=mailbox_id,
            # The DSN's own In-Reply-To names the bounced email as well.
            original_message_ids=[]
            if report.named_address_only
            else [
                *report.original_message_ids,
                *([normalized.in_reply_to] if normalized.in_reply_to else []),
            ],
            referenced_message_ids=[]
            if report.named_address_only
            else [*report.referenced_message_ids, *normalized.references],
            status_code=report.status_code,
            detail=report.diagnostic,
            evidence={
                "source": "DSN",
                "status_code": report.status_code,
                "bounce_type": report.bounce_type,
            },
            trust_recipient=False,
        )

    def _load_checkpoint(
        self,
        provider_name: str,
        cursor_data: str | None,
        is_resync: bool,
    ) -> SyncCheckpoint:
        if is_resync or not cursor_data:
            return SyncCheckpoint(provider=provider_name)
        try:
            data = json.loads(cursor_data)
            cp = SyncCheckpoint.model_validate(data)
            if cp.provider != provider_name:
                return SyncCheckpoint(provider=provider_name)
            return cp
        except Exception:
            logger.warning("reply_sync_checkpoint_reset", extra={"provider": provider_name})
            return SyncCheckpoint(provider=provider_name)

    def _load_and_refresh_credential(
        self,
        *,
        workspace_id: UUID,
        mailbox_id: UUID,
        provider_name: str,
        provider: EmailProvider,
        credential_generation: int,
    ) -> tuple[dict[str, Any], int]:
        """Load and decrypt mailbox credential, performing proactive refresh if required."""
        conn = self.repository.get_mailbox_connection(
            workspace_id=workspace_id,
            mailbox_id=mailbox_id,
            generation=credential_generation,
        )
        if not conn or not conn["credential_ciphertext"]:
            raise AppError(
                code="credentials_missing",
                message=f"Credentials missing for mailbox {mailbox_id}",
            )

        creds = decrypt_credentials(
            conn["credential_ciphertext"],
            conn["nonce"],
            workspace_id,
            mailbox_id,
            provider_name,
            conn["encryption_key_id"],
        )
        credential: dict[str, Any] = dict(creds)
        if conn.get("protected_config"):
            credential.update(conn["protected_config"])

        expires_at = conn["expires_at"]
        if expires_at and expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)

        now = datetime.now(UTC)
        if (
            ProviderCapability.CREDENTIAL_REFRESH in provider.capabilities
            and expires_at
            and (now + CREDENTIAL_REFRESH_SAFETY_MARGIN >= expires_at)
        ):
            refresh_token = creds.get("refresh_token")
            if refresh_token:
                logger.info(
                    "Proactively refreshing access token for mailbox %s (expires at %s)",
                    mailbox_id,
                    expires_at.isoformat(),
                )
                refresh_res = provider.refresh_token(refresh_token)
                new_refresh_token = refresh_res.refresh_token or refresh_token

                new_ct, new_key_id, new_nonce = encrypt_credentials(
                    {
                        "access_token": refresh_res.access_token,
                        "refresh_token": new_refresh_token,
                        "token_type": refresh_res.token_type,
                    },
                    workspace_id,
                    mailbox_id,
                    provider_name,
                )
                new_gen = credential_generation + 1
                new_expires_at = now + timedelta(seconds=refresh_res.expires_in)

                self.repository.rotate_mailbox_connection(
                    workspace_id=workspace_id,
                    mailbox_id=mailbox_id,
                    new_generation=new_gen,
                    credential_ciphertext=new_ct,
                    encryption_key_id=new_key_id,
                    nonce=new_nonce,
                    auth_mechanism=conn.get("auth_mechanism", "OAUTH"),
                    granted_scopes=refresh_res.granted_scopes,
                    expires_at=new_expires_at,
                )
                self.session.commit()
                credential["access_token"] = refresh_res.access_token
                credential_generation = new_gen
                self._credential_generation = new_gen

        return credential, credential_generation

    def reconcile_unresolved_inbound_messages(
        self,
        *,
        workspace_id: UUID,
        mailbox_id: UUID,
        limit: int = 50,
    ) -> int:
        """Periodic sweep to correlate previously UNRESOLVED inbound messages
        whose corresponding outbound messages arrived or completed after the reply.
        The caller commits.
        """
        unresolved_rows = self.repository.find_unresolved_inbound_messages(
            workspace_id=workspace_id,
            mailbox_id=mailbox_id,
            limit=limit,
        )
        if not unresolved_rows:
            return 0

        newly_matched_count = sum(
            self.reconcile_inbound_message(
                workspace_id=workspace_id, mailbox_id=mailbox_id, row=row
            )
            is not None
            for row in unresolved_rows
        )
        if newly_matched_count > 0:
            logger.info(
                "Reconciled %d previously unresolved messages for mailbox %s",
                newly_matched_count,
                mailbox_id,
            )

        return newly_matched_count

    def reconcile_inbound_message(
        self, *, workspace_id: UUID, mailbox_id: UUID, row: dict[str, Any]
    ) -> tuple[ReplyMatchCandidate, int, int] | None:
        """Match one stored UNRESOLVED message (a find_unresolved_inbound_messages
        row). Returns (match, enrollments stopped, messages cancelled), or None
        when it still matches nothing. The caller commits."""
        inbound_id = row["id"]
        participants = row.get("participants") or {}
        from_part = participants.get("from") or {}
        sender_addr = from_part.get("address", "")
        in_reply_to = row.get("in_reply_to")
        refs_str = row.get("references_header") or ""
        references = refs_str.split() if refs_str else []

        rfc_ids = list(references)
        if in_reply_to:
            rfc_ids.insert(0, in_reply_to)

        thread_id = row.get("provider_thread_id")
        candidates = self.repository.load_outbound_candidates(
            workspace_id=workspace_id,
            mailbox_id=mailbox_id,
            rfc_message_ids=rfc_ids,
            sender_address=sender_addr,
            provider_thread_id=thread_id,
        )

        classification = row.get("classification") or InboundClassification.HUMAN_REPLY.value
        if classification == InboundClassification.HUMAN_REPLY.value and is_delivery_notice(
            from_address=sender_addr,
            subject=row.get("subject") or "",
            in_reply_to=in_reply_to,
        ):
            # Stored before such notices were recognized (I-109).
            classification = InboundClassification.AUTOMATED.value
            self.repository.mark_inbound_message_automated(
                workspace_id=workspace_id, inbound_message_id=inbound_id
            )

        # Re-construct minimal normalized representation for matcher
        dummy_normalized = NormalizedInboundMessage(
            provider="UNKNOWN",
            provider_message_id=row["provider_message_id"],
            provider_thread_id=thread_id,
            rfc_message_id=row["rfc_message_id"],
            in_reply_to=in_reply_to,
            references=references,
            from_address=sender_addr,
            from_name=from_part.get("name"),
            to_addresses=[],
            cc_addresses=[],
            bcc_addresses=[],
            subject=row.get("subject") or "",
            content_text=row.get("content_text"),
            content_html=None,
            received_at=row["received_at"],
            classification=classification,
        )

        match_result = ReplyMatcher.match(dummy_normalized, candidates)
        matched_cand = match_result.matched_candidate
        if matched_cand is None:
            if self._answers_us(match_result, workspace_id, mailbox_id, rfc_ids):
                self.repository.mark_inbound_message_matched(
                    workspace_id=workspace_id, inbound_message_id=inbound_id
                )
            return None
        self.repository.mark_inbound_message_matched(
            workspace_id=workspace_id,
            inbound_message_id=inbound_id,
        )
        stopped, cancelled = self._apply_match(
            matched_cand,
            workspace_id=workspace_id,
            mailbox_id=mailbox_id,
            inbound_id=inbound_id,
            normalized=dummy_normalized,
        )
        return matched_cand, stopped, cancelled

    def recover_stale_leases(self, *, batch_size: int = 50) -> int:
        """Sweep and recover expired worker leases on mailbox_sync_states."""
        now = datetime.now(UTC)
        recovered = self.repository.recover_stale_sync_leases(now=now, batch_size=batch_size)
        if recovered > 0:
            self.session.commit()
            logger.info("Recovered %d stale sync leases", recovered)
        return recovered
