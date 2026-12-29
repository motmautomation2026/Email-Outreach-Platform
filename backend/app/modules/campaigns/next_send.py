"""When a launched campaign sends next, and why not sooner (SCRUM-169).

An explanation for the campaign page, never a gate: the scheduler and
sending/gates.py decide. It repeats their conditions in one read.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import UTC, datetime, time, timedelta
from typing import Literal
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import RowMapping, text
from sqlalchemy.orm import Session

from app.modules.campaigns.scheduling import WindowCalendar
from app.modules.rate_limit.policy_service import (
    DAILY_WINDOW_SECONDS,
    MAILBOX_LIMIT_UNIT,
    MIN_CAP_WINDOW_SECONDS,
)

NextSendReason = Literal[
    "CAMPAIGN_START",  # at = the scheduled start
    "PLANNED",  # at = when the next email is planned
    "OUTSIDE_WINDOW",  # at = the next email, in the next sending window
    "DAILY_LIMIT",  # at = when a mailbox may send again
    "MAILBOX_COOLDOWN",  # at = when the provider's back-off ends
    "DUE_NOW",
    "PREPARING",
    "MAILBOX_UNAVAILABLE",
    "NOTHING_WAITING",
]


class CampaignNextSend(BaseModel):
    reason: NextSendReason
    at: datetime | None = None


# One row per mailbox with unsent emails (one row without a mailbox when none has).
_QUERY = text(
    """
    SELECT clock.now, c.status, c.start_at, c.planning_status, m.mailbox_id, m.next_due,
           m.in_flight, m.preparing, s.timezone, s.weekday_set,
           s.window_start_local, s.window_end_local, mb.blocked_until,
           (mb.connection_state = 'CONNECTED' AND mb.policy_state = 'ENABLED'
            AND mb.health_state <> 'DEGRADED' AND mb.circuit_state <> 'OPEN'
            AND mb.pending_safety_count = 0
            AND EXISTS (SELECT 1 FROM public.tenant_rate_policies p
                        WHERE p.workspace_id = c.workspace_id
                          AND p.mailbox_id = mb.id AND p.kind = 'MAILBOX'
                          AND p.window_seconds >= :min_cap_window)) AS can_send,
           (SELECT sent.accepted_at FROM public.messages sent
            WHERE sent.workspace_id = c.workspace_id AND sent.mailbox_id = mb.id
              AND sent.status = 'SENT'
              AND sent.accepted_at > clock.now - interval '1 day'
            ORDER BY sent.accepted_at DESC
            OFFSET (SELECT p.limit_value - 1 FROM public.tenant_rate_policies p
                    WHERE p.workspace_id = c.workspace_id AND p.mailbox_id = mb.id
                      AND p.kind = 'MAILBOX' AND p.unit = :unit
                      AND p.window_seconds = :day AND p.window_kind = 'ROLLING')
            LIMIT 1) AS limit_reached_by
    FROM public.campaigns c
    CROSS JOIN (SELECT COALESCE(CAST(:now AS timestamptz),
                                pg_catalog.transaction_timestamp()) AS now) clock
    LEFT JOIN public.campaign_settings_versions s
      ON s.workspace_id = c.workspace_id AND s.id = c.current_settings_id
    LEFT JOIN LATERAL (
        SELECT q.mailbox_id,
               min(q.due_at) FILTER (
                   WHERE q.status IN ('SCHEDULED', 'RETRY_SCHEDULED')
                     AND q.schedule_generation = c.schedule_generation) AS next_due,
               count(*) FILTER (WHERE q.status IN ('QUEUED', 'SENDING')) AS in_flight,
               count(*) FILTER (
                   WHERE q.status = 'PLANNED'
                      OR (q.status IN ('SCHEDULED', 'RETRY_SCHEDULED')
                          AND q.schedule_generation <> c.schedule_generation)
               ) AS preparing
        FROM public.messages q
        WHERE q.workspace_id = c.workspace_id AND q.campaign_id = c.id
          AND q.status IN ('PLANNED', 'SCHEDULED', 'RETRY_SCHEDULED', 'QUEUED',
                           'SENDING')
        GROUP BY q.mailbox_id
    ) m ON true
    LEFT JOIN public.mailboxes mb
      ON mb.workspace_id = c.workspace_id AND mb.id = m.mailbox_id
    WHERE c.workspace_id = :ws AND c.id = :cid AND c.status IN ('SCHEDULED', 'RUNNING')
    """
)


def campaign_next_send(
    session: Session,
    workspace_id: UUID,
    campaign_id: UUID,
    *,
    now: datetime | None = None,
) -> CampaignNextSend | None:
    """None unless the campaign is SCHEDULED or RUNNING. `now` is for tests: a Python
    clock here would change the query on every pass of a nested read_together, which
    then never finishes."""
    rows = (
        session.execute(
            _QUERY,
            {
                "ws": str(workspace_id),
                "cid": str(campaign_id),
                "now": now,
                "min_cap_window": MIN_CAP_WINDOW_SECONDS,
                "unit": MAILBOX_LIMIT_UNIT,
                "day": DAILY_WINDOW_SECONDS,
            },
        )
        .mappings()
        .all()
    )
    return explain_next_send(rows)


def explain_next_send(rows: Sequence[RowMapping]) -> CampaignNextSend | None:
    if not rows:
        return None
    campaign = rows[0]
    now = campaign["now"]

    def window_from(moment: datetime) -> tuple[datetime, datetime] | None:
        """The sending window open at `moment`, or the next one."""
        if campaign["timezone"] is None:
            return None
        return WindowCalendar(
            moment,
            timezone=campaign["timezone"],
            weekday_set=campaign["weekday_set"],
            window_start_local=_local_time(campaign["window_start_local"]),
            window_end_local=_local_time(campaign["window_end_local"]),
        ).window(0)

    start_at = campaign["start_at"]
    if campaign["status"] == "SCHEDULED" and start_at is not None and start_at > now:
        window = window_from(start_at)
        return CampaignNextSend(
            reason="CAMPAIGN_START", at=window[0] if window else start_at
        )
    if any(row["in_flight"] for row in rows):
        return CampaignNextSend(reason="DUE_NOW")

    waiting = [row for row in rows if row["next_due"] is not None]
    if campaign["planning_status"] != "READY" or not waiting:
        preparing = campaign["planning_status"] != "READY" or any(
            row["preparing"] for row in rows
        )
        return CampaignNextSend(reason="PREPARING" if preparing else "NOTHING_WAITING")
    usable = [row for row in waiting if row["can_send"]]
    if not usable:
        return CampaignNextSend(reason="MAILBOX_UNAVAILABLE")
    return min(
        (_mailbox_next(row, now, window_from) for row in usable),
        key=lambda found: found.at or now,
    )


def _mailbox_next(
    row: RowMapping,
    now: datetime,
    window_from: Callable[[datetime], tuple[datetime, datetime] | None],
) -> CampaignNextSend:
    """The latest of what this mailbox waits for; its cause is the explanation."""
    waits: list[tuple[datetime, NextSendReason]] = [(row["next_due"], "PLANNED")]
    if row["blocked_until"] is not None:
        waits.append((row["blocked_until"], "MAILBOX_COOLDOWN"))
    if row["limit_reached_by"] is not None:
        # The send path hands the email back for the next window after that.
        free_at = row["limit_reached_by"] + timedelta(seconds=DAILY_WINDOW_SECONDS)
        window = window_from(free_at)
        waits.append((window[0] if window else free_at, "DAILY_LIMIT"))
    at, reason = max(waits, key=lambda wait: wait[0])
    if at <= now:
        return CampaignNextSend(reason="DUE_NOW")
    if reason == "PLANNED":
        window = window_from(now)
        # Closed now, and the email is planned for the very next opening.
        if window and window[0] > now and at < window[1]:
            reason = "OUTSIDE_WINDOW"
    return CampaignNextSend(reason=reason, at=at.astimezone(UTC))


def _local_time(value: time | str) -> time:
    return value if isinstance(value, time) else time.fromisoformat(value)
