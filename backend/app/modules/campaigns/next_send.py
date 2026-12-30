"""When a launched campaign sends next, and why not sooner (SCRUM-169).

An explanation for the campaign page, never a gate: the scheduler and
sending/gates.py decide. It repeats their conditions in one read.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import UTC, datetime, time
from typing import Literal
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import RowMapping, text
from sqlalchemy.orm import Session

from app.modules.analytics.metrics import workspace_timezone
from app.modules.campaigns.pacing import per_mailbox_daily
from app.modules.campaigns.scheduling import WindowCalendar
from app.modules.rate_limit.policy_service import (
    DAILY_WINDOW_SECONDS,
    MAILBOX_LIMIT_UNIT,
    MIN_CAP_WINDOW_SECONDS,
)
from app.modules.rate_limit.slots import local_day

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
    # The plan as it stands (I-120): at most this many emails a day, and about when
    # the last one goes out if every lead gets every step.
    per_day: int | None = None
    finishes_at: datetime | None = None


# One row per mailbox with unsent emails (one row without a mailbox when none has).
_QUERY = text(
    """
    SELECT clock.now, c.status, c.start_at, c.planning_status, m.mailbox_id, m.next_due,
           m.in_flight, m.preparing, m.stale, m.finishes_at, m.recipients,
           s.daily_limit,
           (SELECT count(*) FROM public.campaign_mailboxes cm
            WHERE cm.workspace_id = c.workspace_id AND cm.campaign_id = c.id
              AND cm.active) AS mailbox_count,
           (SELECT min(p.limit_value * CAST(:day AS bigint) / p.window_seconds)
            FROM public.tenant_rate_policies p
            WHERE p.workspace_id = c.workspace_id AND p.mailbox_id = mb.id
              AND p.kind = 'MAILBOX' AND p.unit = :unit
              AND p.window_seconds >= :min_cap_window) AS daily_cap,
           s.timezone, s.weekday_set,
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
              AND sent.accepted_at > clock.now - interval '25 hours'
            ORDER BY sent.accepted_at DESC
            OFFSET (SELECT min(p.limit_value) - 1 FROM public.tenant_rate_policies p
                    WHERE p.workspace_id = c.workspace_id AND p.mailbox_id = mb.id
                      AND p.kind = 'MAILBOX' AND p.unit = :unit
                      AND p.window_seconds = :day)
            LIMIT 1) AS limit_reached_by,
           w.defaults->>'timezone' AS workspace_timezone
    FROM public.campaigns c
    JOIN public.workspaces w ON w.id = c.workspace_id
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
               ) AS preparing,
               count(*) FILTER (
                   WHERE q.status IN ('SCHEDULED', 'RETRY_SCHEDULED')
                     AND q.schedule_generation <> c.schedule_generation) AS stale,
               max(GREATEST(q.due_at, clock.now)
                   + make_interval(mins => CAST(st.wait_after AS integer))
               ) AS finishes_at,
               max(1 + cardinality(q.cc_addresses) + cardinality(q.bcc_addresses)
               ) AS recipients
        FROM public.messages q
        LEFT JOIN (
            SELECT step.id,
                   (SELECT COALESCE(sum(later.wait_duration_minutes), 0)
                    FROM public.sequence_steps later
                    WHERE later.workspace_id = step.workspace_id
                      AND later.sequence_id = step.sequence_id
                      AND later.position > step.position) AS wait_after
            FROM public.sequence_steps step
            WHERE step.workspace_id = c.workspace_id
              AND step.sequence_id = c.activated_sequence_id
        ) st ON st.id = q.step_id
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
    found = explain_next_send(rows)
    if found is None or found.reason not in _WITH_PLAN:
        return found
    if any(row["stale"] for row in rows):  # resumed, not planned again yet
        return found
    return found.model_copy(update=_plan(rows))


# There is a plan to describe: emails are waiting and a mailbox can send them.
_WITH_PLAN = frozenset(
    {"PLANNED", "OUTSIDE_WINDOW", "DAILY_LIMIT", "MAILBOX_COOLDOWN", "DUE_NOW"}
)


def _plan(rows: Sequence[RowMapping]) -> dict[str, object]:
    """Per day over the mailboxes that have emails and can send, and the finish."""
    limit = rows[0]["daily_limit"]
    per_day = sum(
        per_mailbox_daily(
            int(row["daily_cap"]) // int(row["recipients"]), limit, row["mailbox_count"]
        )
        for row in rows
        if row["can_send"] and row["daily_cap"] is not None
    )
    finishes = [row["finishes_at"] for row in rows if row["finishes_at"] is not None]
    return {
        "per_day": min(per_day, limit or per_day) or None,
        "finishes_at": max(finishes).astimezone(UTC) if finishes else None,
    }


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
    today, free_at = local_day(now, workspace_timezone(row["workspace_timezone"]))
    if row["limit_reached_by"] is not None and row["limit_reached_by"] >= today:
        # The send path hands the email back for the next window after midnight.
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
