from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol
from uuid import UUID

from app.core.errors import AppError
from app.modules.campaigns.cc_recipients import recipients_for_message
from app.modules.campaigns.message_rendering import render_step_content, reply_subject
from app.modules.campaigns.pacing import (
    MailboxEmail,
    MailboxPacing,
    ReplanPlanner,
    follow_up_due,
)
from app.modules.campaigns.scheduling import WindowCalendar, project_into_window
from app.modules.personalization.version import CAMPAIGN_TYPE_HYPER

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class NextEmailPlan:
    """The next EMAIL step for an enrollment and the total wait before it."""

    step: Mapping[str, Any]
    wait_minutes: int


def plan_next_email(
    steps: Sequence[Mapping[str, Any]], current_position: int
) -> NextEmailPlan | None:
    """The first EMAIL step after `current_position`, with the WAIT steps
    between them summed. None when no email follows (the sequence is finished).

    Pure: no I/O, so the timing rules can be tested exhaustively. A wait is an
    elapsed duration (CAMPAIGN_ENGINE.md: a day is 24 elapsed hours), so the
    waits are simply added.
    """
    wait_minutes = 0
    for step in sorted(steps, key=lambda s: s["position"]):
        if step["position"] <= current_position:
            continue
        if step["kind"] == "WAIT":
            wait_minutes += int(step["wait_duration_minutes"] or 0)
            continue
        return NextEmailPlan(step=step, wait_minutes=wait_minutes)
    return None


def compute_due_at(
    accepted_at: datetime,
    wait_minutes: int,
    *,
    timezone: str,
    weekday_set: int,
    window_start_local: Any,
    window_end_local: Any,
) -> datetime:
    """Earliest send time for a follow-up: the previous message's provider
    acceptance time plus the wait, moved into the next allowed sending window.

    Anchoring on the persisted acceptance time (not queue or first-attempt
    time) is the documented rule; the send gates re-check limits later.
    """
    return project_into_window(
        accepted_at + timedelta(minutes=wait_minutes),
        timezone=timezone,
        weekday_set=weekday_set,
        window_start_local=window_start_local,
        window_end_local=window_end_local,
    )


class ProgressionRepository(Protocol):
    """What ProgressionService needs from CampaignWorkerRepository."""

    def get_progression_context(
        self, *, workspace_id: UUID, campaign_id: UUID
    ) -> Mapping[str, Any] | None: ...

    def list_sequence_steps(
        self, *, workspace_id: UUID, sequence_id: UUID
    ) -> Sequence[Mapping[str, Any]]: ...

    def fetch_progressable_enrollments(
        self,
        *,
        workspace_id: UUID,
        campaign_id: UUID,
        limit: int,
        after_id: UUID | None = None,
    ) -> Sequence[Mapping[str, Any]]: ...

    def insert_followup_message(self, **kwargs: Any) -> UUID | None: ...

    def refresh_enrollment_variables(
        self, *, workspace_id: UUID, enrollment_ids: Sequence[UUID | str]
    ) -> dict[str, dict[str, Any]]: ...

    def render_message(self, **kwargs: Any) -> None: ...

    def mark_generation_pending(self, **kwargs: Any) -> bool: ...

    def advance_enrollment(self, **kwargs: Any) -> bool: ...

    def complete_enrollment(self, **kwargs: Any) -> bool: ...

    def fail_enrollment(self, **kwargs: Any) -> bool: ...

    # Only used when overdue follow-ups are spread (ProgressionService with pacing).
    def lock_campaign_for_planning(self, **kwargs: Any) -> None: ...

    def list_eligible_campaign_mailboxes(
        self, *, workspace_id: UUID, campaign_id: UUID
    ) -> Sequence[Mapping[str, Any]]: ...

    def max_recipients_per_email(
        self, *, workspace_id: UUID, campaign_id: UUID
    ) -> int: ...

    def list_mailbox_limit_policies(
        self, *, workspace_id: UUID, mailbox_ids: list[UUID]
    ) -> dict[UUID, list[dict[str, Any]]]: ...

    def list_mailbox_emails(
        self, **kwargs: Any
    ) -> dict[UUID, list[MailboxEmail]]: ...

    def workspace_timezone(self, *, workspace_id: UUID) -> str: ...


@dataclass
class ProgressionSummary:
    fetched: int = 0
    advanced: int = 0
    completed: int = 0
    failed: int = 0
    skipped: int = 0
    # Keyset cursor for the next chunk of the same sweep: rows that are skipped
    # stay eligible, so a chunk must be able to continue past them.
    last_enrollment_id: UUID | None = None
    reasons: dict[str, int] = field(default_factory=dict)
    spread: int = 0

    def skip(self, reason: str) -> None:
        self.skipped += 1
        self.reasons[reason] = self.reasons.get(reason, 0) + 1


class ProgressionService:
    """Creates the next email for enrollments whose current email was accepted.

    Level-triggered: it looks at persisted state ("current message is SENT but
    the enrollment still points at it"), not at events, so it does not matter
    which path recorded the acceptance (send worker, reconciliation, sync) and a
    missed run only delays progression to the next run. Everything for one
    enrollment -- the new message, its rendering and the pointer move -- happens
    in the caller's single transaction, so a crash replays cleanly, and the
    unique (enrollment, step) message key stops a race from creating two.

    Pause, reply, unsubscribe and suppression are honoured without special
    cases here: a campaign that is not RUNNING is not selected, a STOPPED
    enrollment is not ACTIVE, and the send gates remain the authoritative
    check when a scheduled follow-up comes due.
    """

    def __init__(
        self,
        repo: ProgressionRepository,
        is_suppressed: Callable[[UUID, UUID], bool],
        *,
        personalization_lead_seconds: int = 3600,
        personalization_max_attempts: int = 3,
        default_pacing: MailboxPacing | None = None,
        overdue_grace: timedelta = timedelta(minutes=2),
    ) -> None:
        self.repo = repo
        self.is_suppressed = is_suppressed
        # With pacing, a follow-up whose time already passed (typically because the
        # campaign was paused longer than its wait) is spread over the next sending
        # windows, per mailbox, instead of everything becoming due at once. Without
        # it (None) behaviour is exactly as before. A follow-up that is only a little
        # late -- normal sweep lag -- keeps its time: `overdue_grace`.
        self.default_pacing = default_pacing
        self.overdue_grace = overdue_grace
        # Only used for hyper-personalized campaigns (ADR-0011).
        self.personalization_lead_seconds = personalization_lead_seconds
        self.personalization_max_attempts = personalization_max_attempts

    def advance_batch(
        self,
        *,
        workspace_id: UUID,
        campaign_id: UUID,
        limit: int,
        after_id: UUID | None = None,
        now: datetime | None = None,
    ) -> ProgressionSummary:
        summary = ProgressionSummary()
        now = now or datetime.now(UTC)
        planner: ReplanPlanner | None = None
        ctx = self.repo.get_progression_context(
            workspace_id=workspace_id, campaign_id=campaign_id
        )
        if ctx is None:
            # Not RUNNING/READY (paused, completed, superseded): nothing to plan.
            return summary

        steps = list(
            self.repo.list_sequence_steps(
                workspace_id=workspace_id,
                sequence_id=UUID(str(ctx["activated_sequence_id"])),
            )
        )
        steps_by_id = {str(s["id"]): s for s in steps}
        window: dict[str, Any] = {
            "timezone": ctx["timezone"],
            "weekday_set": int(ctx["weekday_set"]),
            "window_start_local": ctx["window_start_local"],
            "window_end_local": ctx["window_end_local"],
        }
        rows = self.repo.fetch_progressable_enrollments(
            workspace_id=workspace_id,
            campaign_id=campaign_id,
            limit=limit,
            after_id=after_id,
        )
        summary.fetched = len(rows)
        if rows:
            summary.last_enrollment_id = UUID(str(rows[-1]["enrollment_id"]))
        # Lead edits reach follow-ups planned from now on (ADR-0026 §6).
        fresh = (
            self.repo.refresh_enrollment_variables(
                workspace_id=workspace_id,
                enrollment_ids=sorted({str(r["enrollment_id"]) for r in rows}),
            )
            if rows and ctx.get("campaign_type") != CAMPAIGN_TYPE_HYPER
            else {}
        )

        for row in rows:
            enrollment_id = UUID(str(row["enrollment_id"]))
            current = steps_by_id.get(str(row["next_step_id"]))
            if current is None:
                summary.skip("unknown_current_step")
                continue

            if row["message_status"] == "FAILED":
                # The email could not be sent for good: no next step.
                if self.repo.fail_enrollment(
                    workspace_id=workspace_id,
                    enrollment_id=enrollment_id,
                    expected_step_id=UUID(str(current["id"])),
                ):
                    summary.failed += 1
                else:
                    summary.skip("concurrent_change")
                continue

            accepted_at: datetime = row["accepted_at"]
            plan = plan_next_email(steps, int(current["position"]))
            if plan is None:
                if self.repo.complete_enrollment(
                    workspace_id=workspace_id,
                    enrollment_id=enrollment_id,
                    expected_step_id=UUID(str(current["id"])),
                    accepted_at=accepted_at,
                ):
                    summary.completed += 1
                else:
                    summary.skip("concurrent_change")
                continue

            address_id = UUID(str(row["address_id"]))
            # Courtesy check only (the send gate is authoritative): don't build
            # a message for an address that is already suppressed.
            if self.is_suppressed(workspace_id, address_id):
                summary.skip("suppressed")
                continue
            if row["assigned_mailbox_id"] is None or not row["sender_address"]:
                summary.skip("no_sender")
                continue

            try:
                due_at = compute_due_at(accepted_at, plan.wait_minutes, **window)
            except AppError:
                logger.warning(
                    "No sending window for follow-up",
                    extra={"campaign_id": str(campaign_id)},
                )
                summary.skip("no_sending_window")
                continue

            if self.default_pacing is not None and due_at < now - self.overdue_grace:
                if planner is None:
                    planner = self._spread_planner(
                        workspace_id, campaign_id, ctx, window, now
                    )
                # Never earlier than accepted_at + wait: spreading only moves later.
                due_at = max(
                    planner.place(
                        UUID(str(row["assigned_mailbox_id"])),
                        earliest=now,
                        message_id=enrollment_id,
                    ),
                    due_at,
                )
                summary.spread += 1
            elif self.default_pacing is not None:
                # From accepted_at + wait, before it is moved into a window: that is
                # what tells whether the wait ended while the window was closed.
                due_at = follow_up_due(
                    WindowCalendar(
                        accepted_at + timedelta(minutes=plan.wait_minutes), **window
                    ),
                    f"{enrollment_id}:{plan.step['id']}",
                )

            hyper = ctx.get("campaign_type") == CAMPAIGN_TYPE_HYPER
            # ADR-0021: the parent is the email the lead was just sent (the row's
            # SENT message). A reply must come from the same mailbox; if the lead
            # was moved to another one it goes out unthreaded with the same subject.
            # Personalized follow-ups store it too: the writer takes the subject
            # from it.
            threaded = bool(plan.step.get("email_same_thread"))
            reply_to: UUID | None = None
            if threaded and str(row["message_mailbox_id"]) == str(
                row["assigned_mailbox_id"]
            ):
                reply_to = UUID(str(row["message_id"]))
            elif threaded:
                logger.info(
                    "Same-thread follow-up planned unthreaded: mailbox changed",
                    extra={"enrollment_id": str(enrollment_id)},
                )
            variables = (
                fresh.get(str(enrollment_id)) or row["frozen_variables"] or {}
            )
            # ADR-0027 D6: a same-thread step keeps the CC its thread already showed.
            copies = recipients_for_message(
                campaign_cc=ctx.get("campaign_cc"),
                campaign_bcc=ctx.get("campaign_bcc"),
                step_mode=plan.step.get("email_cc_mode"),
                step_cc=plan.step.get("step_cc"),
                step_bcc=plan.step.get("step_bcc"),
                variables=variables,
                to_address=row["frozen_destination"],
                sender_address=row["sender_address"],
                parent_cc=(row.get("message_cc") or []) if threaded else None,
            )
            rendered = (
                None
                if hyper
                else render_step_content(
                    subject=plan.step["email_subject"] or "",
                    body_html=plan.step["email_body_html"],
                    preheader=plan.step.get("email_preheader"),
                    editor_mode=plan.step.get("email_editor_mode"),
                    frozen_variables=variables,
                    renderer_version=1,
                    thread_subject=(
                        reply_subject(row["message_subject"] or "")
                        if threaded
                        else None
                    ),
                    cc=copies.cc,
                    bcc=copies.bcc,
                )
            )
            message_id = self.repo.insert_followup_message(
                workspace_id=workspace_id,
                campaign_id=campaign_id,
                sequence_id=UUID(str(ctx["activated_sequence_id"])),
                step_id=UUID(str(plan.step["id"])),
                enrollment_id=enrollment_id,
                mailbox_id=UUID(str(row["assigned_mailbox_id"])),
                address_id=address_id,
                schedule_generation=int(ctx["schedule_generation"]),
                reply_to_message_id=reply_to,
            )
            if message_id is not None and hyper:
                # The follow-up is written just in time by the personalization
                # worker (ADR-0011); it stays PLANNED with its intended time.
                self.repo.mark_generation_pending(
                    workspace_id=workspace_id,
                    campaign_id=campaign_id,
                    sequence_id=UUID(str(ctx["activated_sequence_id"])),
                    step_id=UUID(str(plan.step["id"])),
                    enrollment_id=enrollment_id,
                    message_id=message_id,
                    due_at=due_at,
                    anchor_at=accepted_at,
                    next_attempt_at=due_at
                    - timedelta(seconds=self.personalization_lead_seconds),
                    max_attempts=self.personalization_max_attempts,
                )
            elif message_id is not None:
                assert rendered is not None
                self.repo.render_message(
                    workspace_id=workspace_id,
                    message_id=message_id,
                    content_subject=rendered.subject,
                    content_body_html=rendered.body_html,
                    content_digest=rendered.content_digest,
                    frozen_destination=row["frozen_destination"],
                    frozen_sender_address=row["sender_address"],
                    frozen_sender_name=row["sender_name"],
                    due_at=due_at,
                    anchor_at=accepted_at,
                    cc_addresses=rendered.cc,
                    bcc_addresses=rendered.bcc,
                )
            # A None message_id means a message for this step already exists
            # (an earlier run got that far); still move the pointer.
            if self.repo.advance_enrollment(
                workspace_id=workspace_id,
                enrollment_id=enrollment_id,
                expected_step_id=UUID(str(current["id"])),
                next_step_id=UUID(str(plan.step["id"])),
                next_position=int(plan.step["position"]),
                accepted_at=accepted_at,
            ):
                summary.advanced += 1
            else:
                summary.skip("concurrent_change")
        return summary

    def _spread_planner(
        self,
        workspace_id: UUID,
        campaign_id: UUID,
        ctx: Mapping[str, Any],
        window: Mapping[str, Any],
        now: datetime,
    ) -> ReplanPlanner:
        """The planner for this batch's overdue follow-ups: the resume's (I-120), so
        they fit beside everything the mailbox sent today or has planned. Built (and
        the campaign row locked, so a concurrent sweep or reconcile cannot read the
        same free slots) only when a batch actually has overdue work."""
        assert self.default_pacing is not None
        self.repo.lock_campaign_for_planning(
            workspace_id=workspace_id, campaign_id=campaign_id
        )
        mailbox_ids = [
            UUID(str(r["mailbox_id"]))
            for r in self.repo.list_eligible_campaign_mailboxes(
                workspace_id=workspace_id, campaign_id=campaign_id
            )
        ]
        policies = self.repo.list_mailbox_limit_policies(
            workspace_id=workspace_id, mailbox_ids=mailbox_ids
        )
        return ReplanPlanner(
            WindowCalendar(now, **window),
            project=lambda at: project_into_window(at, **window),
            mailbox_count=len(mailbox_ids),
            campaign_daily_limit=ctx.get("daily_limit"),
            policies=policies,
            default=self.default_pacing,
            recipients=self.repo.max_recipients_per_email(
                workspace_id=workspace_id, campaign_id=campaign_id
            ),
            emails=self.repo.list_mailbox_emails(
                workspace_id=workspace_id,
                campaign_id=campaign_id,
                mailbox_ids=mailbox_ids,
                generation=int(ctx["schedule_generation"]),
                keeps_times=ctx.get("campaign_type") == CAMPAIGN_TYPE_HYPER,
                now=now,
            ),
            campaign_id=campaign_id,
            timezone=self.repo.workspace_timezone(workspace_id=workspace_id),
        )
