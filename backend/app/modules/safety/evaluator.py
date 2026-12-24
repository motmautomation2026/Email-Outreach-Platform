"""Automatic protection: hold a mailbox whose bounce rate has become dangerous.

Every few minutes reply sync visits each connected mailbox and is where bounces
(delivery failure notices) are first seen, so this runs at the end of that visit.
If the mailbox's bounce rate over the last seven days is above the configured
limit (SAFETY_AUTO_HOLD_BOUNCE_RATE, once SAFETY_AUTO_HOLD_MIN_SENT emails were
sent; off entirely with SAFETY_AUTO_HOLD_ENABLED=false) a safety hold is placed on
that mailbox alone. The send path already refuses to send while a mailbox has
an active hold, so nothing else is needed to stop it. Nothing here releases a hold: a person does that, after looking
at why the list bounced.

Managers get one in-app notification per hold. Soft bounces, the recipient's own mail
loops and restricted groups do not count (bounce_reasons.py).

Only bounces are acted on. Spam complaints need a feedback loop that no provider
integration provides yet, so there is nothing to measure.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.db.context import enter_worker_scope
from app.modules.notifications.managers import notify_managers_once
from app.modules.safety.bounce_reasons import counts_toward_hold, tally
from app.modules.safety.bounce_stats import mailbox_bounce_rows
from app.modules.safety.thresholds import Level, bounce_level, rate_percent

logger = logging.getLogger(__name__)

EVALUATION_WINDOW = timedelta(days=7)
AUTO_BOUNCE_PREFIX = "auto-bounce:"


@dataclass(frozen=True)
class SafetyEvaluation:
    sent: int
    bounced: int
    bounce_rate: float
    level: Level | None
    # True when this evaluation placed a new hold.
    held: bool


def auto_bounce_identity(mailbox_id: UUID, when: datetime) -> str:
    """One hold per mailbox per UTC day: a repeat the same day changes nothing."""
    return f"{AUTO_BOUNCE_PREFIX}{mailbox_id}:{when.astimezone(UTC):%Y-%m-%d}"


def limit_percent(threshold: float) -> float:
    """A configured fraction (0.3) as the percentage it is compared with (30.0)."""
    return round(threshold * 100, 2)


def hold_reason(bounced: int, sent: int, rate: float, limit: float) -> str:
    """`rate` and `limit` are percentages."""
    return (
        f"Bounce rate {rate}% over the last 7 days ({bounced} of {sent} emails), "
        f"above the {limit:g}% limit. "
        "Sending from this mailbox is paused until a person releases it."
    )


def end_of_utc_day(now: datetime) -> datetime:
    """When a release made at `now` stops protecting the mailbox from a new hold."""
    midnight = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight + timedelta(days=1)


_HOLD_NUMBERS = re.compile(
    r"^Bounce rate ([\d.]+)% over the last 7 days \((\d+) of (\d+) emails\)"
)


def hold_numbers(reason: str) -> tuple[float, int, int] | None:
    """(rate, bounced, sent) as they were when `hold_reason` was written."""
    found = _HOLD_NUMBERS.match(reason)
    return (float(found[1]), int(found[2]), int(found[3])) if found else None


class MailboxSafetyEvaluator:
    def __init__(self, session: Session, settings: Settings | None = None) -> None:
        # Imported here because reply sync imports this module: a module-level
        # import would be circular.
        from app.modules.replies.repository import ReplyRepository

        self.session = session
        self.settings = settings or get_settings()
        self.replies = ReplyRepository(session)

    def _counts(
        self, *, workspace_id: UUID, mailbox_id: UUID, since: datetime
    ) -> tuple[int, int]:
        """Emails accepted since `since`, and how many bounced for a reason that
        speaks against the list: soft bounces, the recipient's own mail loops and
        restricted groups are left out (bounce_reasons.py, I-102). The dashboard
        still counts every bounce.
        """
        enter_worker_scope(
            self.session, workspace_id=workspace_id, role_name="app_worker_general"
        )
        rows = mailbox_bounce_rows(
            self.session, workspace_id=workspace_id, mailbox_id=mailbox_id, since=since
        )
        bounced = sum(n for c, n in tally(rows).items() if counts_toward_hold(c))
        return sum(int(r["n"]) for r in rows), bounced

    def _held_or_released_today(
        self, *, workspace_id: UUID, mailbox_id: UUID, now: datetime
    ) -> bool:
        """An automatic hold on this mailbox is still waiting for a person, or a
        person released one today (whatever day it was from): their decision stands
        until the end of the UTC day."""
        tomorrow = end_of_utc_day(now)
        enter_worker_scope(
            self.session, workspace_id=workspace_id, role_name="app_worker_sync"
        )
        found = self.session.execute(
            text(
                """
                SELECT 1 FROM public.safety_holds
                WHERE workspace_id = :ws AND target_mailbox_id = :mid
                  AND source_work_identity LIKE :prefix
                  AND (status = 'ACTIVE'
                       OR (resolved_at >= :today AND resolved_at < :tomorrow))
                LIMIT 1
                """
            ),
            {
                "ws": str(workspace_id),
                "mid": str(mailbox_id),
                "prefix": f"{AUTO_BOUNCE_PREFIX}{mailbox_id}:%",
                "today": tomorrow - timedelta(days=1),
                "tomorrow": tomorrow,
            },
        ).first()
        return found is not None

    def _notify(
        self,
        workspace_id: UUID,
        mailbox_id: UUID,
        now: datetime,
        bounced: int,
        sent: int,
        rate: float,
    ) -> None:
        """Tell the managers, once per hold. In a savepoint: a notification that
        cannot be written must not undo the hold."""
        try:
            with self.session.begin_nested():
                enter_worker_scope(
                    self.session,
                    workspace_id=workspace_id,
                    role_name="app_worker_general",
                )
                address = self.session.execute(
                    text(
                        "SELECT original_address FROM public.mailboxes "
                        "WHERE workspace_id = :ws AND id = :mid"
                    ),
                    {"ws": str(workspace_id), "mid": str(mailbox_id)},
                ).scalar()
                notify_managers_once(
                    self.session,
                    workspace_id=workspace_id,
                    event_type="mailbox.bounce_hold",
                    aggregate_type="mailbox",
                    aggregate_id=mailbox_id,
                    semantic_key=auto_bounce_identity(mailbox_id, now),
                    payload={"bounce_rate": rate, "bounced": bounced, "sent": sent},
                    summary=(
                        f"Mailbox {address} is paused: {rate}% of its emails bounced "
                        f"({bounced} of {sent}). Nothing is sent from it until a "
                        "manager releases the hold."
                    ),
                    resource_link=f"/app/mailboxes/{mailbox_id}",
                )
        except Exception:
            logger.exception(
                "MAILBOX_HOLD_NOTIFICATION_FAILED workspace=%s mailbox=%s",
                workspace_id,
                mailbox_id,
            )

    def evaluate(
        self,
        *,
        workspace_id: UUID,
        mailbox_id: UUID,
        now: datetime | None = None,
    ) -> SafetyEvaluation:
        """Look at one mailbox and hold it if its bounce rate is over the limit.

        `level` is the dashboard's reading (thresholds.py); the hold decision uses
        the SAFETY_AUTO_HOLD_* settings. Existing holds are never released here.

        Runs in the caller's transaction; the caller commits.
        """
        now = now or datetime.now(UTC)
        sent, bounced = self._counts(
            workspace_id=workspace_id,
            mailbox_id=mailbox_id,
            since=now - EVALUATION_WINDOW,
        )
        rate = rate_percent(bounced, sent)
        level = bounce_level(rate, sent)
        limit = limit_percent(self.settings.safety_auto_hold_bounce_rate)
        over_limit = sent >= self.settings.safety_auto_hold_min_sent and rate > limit
        if not over_limit:
            return SafetyEvaluation(sent, bounced, rate, level, held=False)

        if not self.settings.safety_auto_hold_enabled:
            logger.info(
                "mailbox_auto_hold_disabled_would_hold",
                extra={
                    "mailbox_id": str(mailbox_id),
                    "bounce_rate": rate,
                    "limit_percent": limit,
                },
            )
            return SafetyEvaluation(sent, bounced, rate, level, held=False)

        if self._held_or_released_today(
            workspace_id=workspace_id, mailbox_id=mailbox_id, now=now
        ):
            return SafetyEvaluation(sent, bounced, rate, level, held=False)

        inserted = self.replies.insert_safety_hold(
            workspace_id=workspace_id,
            mailbox_id=mailbox_id,
            source_identity=auto_bounce_identity(mailbox_id, now),
            reason=hold_reason(bounced, sent, rate, limit),
        )
        if inserted:
            # In the message itself: the log formatters drop `extra`.
            logger.warning(
                "MAILBOX_AUTO_HELD workspace=%s mailbox=%s bounce_rate=%s "
                "bounced=%d sent=%d",
                workspace_id,
                mailbox_id,
                rate,
                bounced,
                sent,
            )
            self._notify(workspace_id, mailbox_id, now, bounced, sent, rate)
        return SafetyEvaluation(sent, bounced, rate, level, held=bool(inserted))
