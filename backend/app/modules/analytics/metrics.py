"""The one definition of every outreach number (I-112), written down in
docs/product/METRICS.md. The dashboard, campaign analytics, campaign list and inbox
counts all come from here: change a definition here or nowhere.

Leads are counted, not messages: `lead_id`, so somebody in two campaigns is one lead
of the workspace. Every fact is dated by when it happened, not when we noticed it.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Literal
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.orm import Session

DEFAULT_TIMEZONE = "Asia/Kolkata"
# Campaigns above this (% of leads contacted) are listed under "Needs attention".
HIGH_BOUNCE_PERCENT = 5.0


def _human(alias: str) -> str:
    return f"COALESCE({alias}.classification, 'HUMAN_REPLY') = 'HUMAN_REPLY'"


def _auto(alias: str) -> str:
    return f"{alias}.classification IN ('OUT_OF_OFFICE', 'AUTOMATED')"


# A lead replied (I-110): a stored message matched to an email of the campaign. One row
# per message; conditions for WHERE follow with l.* and im.*.
MATCHED_REPLIES = f"""public.inbound_outreach_links l
            JOIN public.inbound_messages im
              ON im.workspace_id = l.workspace_id AND im.id = l.inbound_message_id
             AND im.association_status = 'MATCHED' AND l.status = 'CONFIRMED'
             AND ({_human("im")} OR {_auto("im")})"""
IS_HUMAN = _human("im")


def _conversation_has(kind_sql: str) -> str:
    return (
        "EXISTS (SELECT 1 FROM public.inbound_messages km "
        "WHERE km.workspace_id = c.workspace_id AND km.conversation_id = c.id "
        f"AND km.association_status = 'MATCHED' AND {kind_sql})"
    )


# The same split for a conversation `c` of the inbox. One with both kinds is a reply.
CONVERSATION_IS_REPLY = _conversation_has(_human("km"))
CONVERSATION_IS_AUTO = (
    f"({_conversation_has(_auto('km'))} AND NOT {CONVERSATION_IS_REPLY})"
)
# Something a person wrote has not been read: a later automatic answer in the same
# conversation does not bring the badge back.
HAS_UNREAD_REPLY = _conversation_has(
    f"{_human('km')} AND (c.read_at IS NULL OR km.received_at > c.read_at)"
)


def count_unread_replies(session: Session, workspace_id: UUID) -> int:
    """Conversations, not archived, with a real reply nobody has read."""
    value = session.execute(
        text(
            f"""
            SELECT COUNT(*) FROM public.conversations c
            WHERE c.workspace_id = :ws AND c.archived_at IS NULL AND {HAS_UNREAD_REPLY}
            """
        ),
        {"ws": str(workspace_id)},
    ).scalar()
    return int(value or 0)


# ---------------------------------------------------------------------------
# periods
# ---------------------------------------------------------------------------

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_FAR_FUTURE = datetime(2200, 1, 1, tzinfo=UTC)


@dataclass(frozen=True)
class Window:
    """[start, end) and the period it is compared with. `days` is None for all time."""

    timezone: str
    start: datetime
    end: datetime
    previous_start: datetime
    previous_end: datetime
    days: tuple[date, date] | None  # first and last calendar day, inclusive

    def each_day(self) -> list[date]:
        if self.days is None:
            return []
        first, last = self.days
        return [first + timedelta(days=n) for n in range((last - first).days + 1)]


def workspace_timezone(stored: str | None) -> str:
    """`workspaces.defaults.timezone` if it is a real one, else the default."""
    try:
        if stored:
            ZoneInfo(stored)
            return stored
    except (ZoneInfoNotFoundError, ValueError):
        pass
    return DEFAULT_TIMEZONE


def local_midnight(day: date, timezone: str) -> datetime:
    return datetime.combine(day, time.min, tzinfo=ZoneInfo(timezone)).astimezone(UTC)


def day_window(first: date, last: date, timezone: str, now: datetime) -> Window:
    """Whole days in the workspace's timezone. A period still running is compared with
    the same part of the previous one: today until 14:00 with yesterday until 14:00."""
    length = last - first + timedelta(days=1)
    start = local_midnight(first, timezone)
    end = local_midnight(last + timedelta(days=1), timezone)
    previous_start = local_midnight(first - length, timezone)
    elapsed = max(min(now, end) - start, timedelta(0))
    return Window(
        timezone=timezone,
        start=start,
        end=end,
        previous_start=previous_start,
        previous_end=min(previous_start + elapsed, start),
        days=(first, last),
    )


ALL_TIME = Window(DEFAULT_TIMEZONE, _EPOCH, _FAR_FUTURE, _EPOCH, _EPOCH, None)


# ---------------------------------------------------------------------------
# counts
# ---------------------------------------------------------------------------


class MetricTotals(BaseModel):
    contacted: int = 0
    sent: int = 0
    replies: int = 0
    auto_replies: int = 0
    bounces: int = 0
    opens: int = 0
    unsubscribes: int = 0
    # Percent of leads contacted.
    reply_rate: float = 0.0
    auto_reply_rate: float = 0.0
    bounce_rate: float = 0.0
    open_rate: float = 0.0
    unsubscribe_rate: float = 0.0


class DailyCount(BaseModel):
    date: date
    sent: int = 0
    replies: int = 0
    bounces: int = 0


GroupBy = Literal["campaign_id", "mailbox_id", "step_id", "day"]


@dataclass
class Counts:
    current: MetricTotals
    previous: MetricTotals
    # Of the current period, by campaign, mailbox, step or day.
    groups: dict[GroupBy, dict[Any, MetricTotals]]

    def of(self, group: GroupBy, key: Any) -> MetricTotals:
        return self.groups[group].get(key) or MetricTotals()

    def daily(self, window: Window) -> list[DailyCount]:
        """Every day of the period, empty ones included."""
        out = []
        for day in window.each_day():
            n = self.of("day", day)
            out.append(
                DailyCount(date=day, sent=n.sent, replies=n.replies, bounces=n.bounces)
            )
        return out


def _rate(leads: int, contacted: int) -> float:
    """Capped: an event of the period may belong to an email sent before it, or to one
    whose send is not confirmed (UNKNOWN_OUTCOME)."""
    return min(round(leads * 100 / contacted, 2), 100.0) if contacted else 0.0


def _totals(row: Any) -> MetricTotals:
    contacted = int(row["contacted"])
    leads = {
        "reply": int(row["replies"]),
        "auto_reply": int(row["any_reply"]) - int(row["replies"]),
        "bounce": int(row["bounces"]),
        "open": int(row["opens"]),
        "unsubscribe": int(row["unsubscribes"]),
    }
    return MetricTotals(
        contacted=contacted,
        sent=int(row["sent"]),
        replies=leads["reply"],
        auto_replies=leads["auto_reply"],
        bounces=leads["bounce"],
        opens=leads["open"],
        unsubscribes=leads["unsubscribe"],
        **{f"{name}_rate": _rate(n, contacted) for name, n in leads.items()},
    )


def _facts(campaigns_only: bool) -> str:
    """One row per thing that happened, in either period."""

    def during(at: str) -> str:
        return (
            f"{at} >= :previous_start AND {at} < :end "
            f"AND ({at} >= :start OR {at} < :previous_end)"
        )

    def of(column: str) -> str:
        return f"AND {column} = ANY(CAST(:cids AS uuid[]))" if campaigns_only else ""

    return f"""
        SELECT 'SENT' AS kind, m.accepted_at AS at, m.enrollment_id, m.campaign_id,
               m.mailbox_id, m.step_id
        FROM public.messages m
        WHERE m.workspace_id = :ws AND m.purpose = 'CAMPAIGN' AND m.status = 'SENT'
          AND {during("m.accepted_at")} {of("m.campaign_id")}
        UNION ALL
        SELECT CASE WHEN {IS_HUMAN} THEN 'REPLY' ELSE 'AUTO' END, im.received_at,
               l.enrollment_id, l.campaign_id, l.mailbox_id, rm.step_id
        FROM {MATCHED_REPLIES}
            JOIN public.messages rm
              ON rm.workspace_id = l.workspace_id AND rm.id = l.outbound_message_id
        WHERE l.workspace_id = :ws AND l.enrollment_id IS NOT NULL
          AND {during("im.received_at")} {of("l.campaign_id")}
        UNION ALL
        SELECT 'BOUNCE', b.first_occurred_at, m.enrollment_id, m.campaign_id,
               m.mailbox_id, m.step_id
        FROM public.message_events b
            JOIN public.messages m
              ON m.workspace_id = b.workspace_id AND m.id = b.message_id
             AND m.purpose = 'CAMPAIGN'
        WHERE b.workspace_id = :ws AND b.kind = 'BOUNCED' AND b.bounce_type = 'HARD'
          AND {during("b.first_occurred_at")} {of("m.campaign_id")}
        UNION ALL
        SELECT 'OPEN', o.qualified_at, m.enrollment_id, m.campaign_id,
               m.mailbox_id, m.step_id
        FROM public.message_events o
            JOIN public.messages m
              ON m.workspace_id = o.workspace_id AND m.id = o.message_id
             AND m.purpose = 'CAMPAIGN'
        WHERE o.workspace_id = :ws AND o.kind = 'OPENED'
          AND {during("o.qualified_at")} {of("m.campaign_id")}
        UNION ALL
        SELECT 'UNSUBSCRIBE', ro.occurred_at, ro.enrollment_id, ue.campaign_id,
               ue.assigned_mailbox_id, CAST(NULL AS uuid)
        FROM public.recipient_outcomes ro
            JOIN public.campaign_enrollments ue
              ON ue.workspace_id = ro.workspace_id AND ue.id = ro.enrollment_id
        WHERE ro.workspace_id = :ws AND ro.kind = 'UNSUBSCRIBED'
          AND {during("ro.occurred_at")} {of("ue.campaign_id")}
    """


def read_counts(
    session: Session,
    workspace_id: UUID,
    window: Window,
    *,
    group_by: Sequence[GroupBy] = (),
    campaign_ids: Sequence[UUID] | None = None,
) -> Counts:
    """Every number of the period, its previous period and each group, in one query, so
    a total and its breakdown can never come from different data."""
    days = window.each_day()
    columns = "".join(f", {column}" for column in group_by)
    sets = "".join(f", (is_current, {column})" for column in group_by)
    # One bit per column, 0 for the one the row is grouped by.
    grouping = f"GROUPING({', '.join(group_by)})" if group_by else "0"
    total = 2 ** len(group_by) - 1
    grouped_by = {total - 2**i: g for i, g in enumerate(reversed(group_by))}
    params: dict[str, Any] = {
        "ws": str(workspace_id),
        # Day n of the period starts at the n-th of these (from 1).
        "midnights": [local_midnight(d, window.timezone) for d in days],
        "start": window.start,
        "end": window.end,
        "previous_start": window.previous_start,
        "previous_end": window.previous_end,
    }
    if campaign_ids is not None:
        params["cids"] = [str(i) for i in campaign_ids]
    rows = session.execute(
        text(
            f"""
            WITH facts AS ({_facts(campaign_ids is not None)}),
            per_lead AS (
                SELECT f.*, e.lead_id, f.at >= :start AS is_current
                FROM facts f
                JOIN public.campaign_enrollments e
                  ON e.workspace_id = :ws AND e.id = f.enrollment_id
            ),
            dated AS (
                -- A lead's replies (or bounces) go on the day of the first one, so the
                -- days of the chart add up to the total.
                SELECT p.*, width_bucket(
                    CASE WHEN kind = 'SENT' THEN at
                    ELSE min(at) OVER (PARTITION BY is_current, kind, lead_id) END,
                    CAST(:midnights AS timestamptz[])) AS day
                FROM per_lead p
            )
            SELECT is_current{columns}, {grouping} AS grouped,
                   COUNT(*) FILTER (WHERE kind = 'SENT') AS sent,
                   COUNT(DISTINCT lead_id) FILTER (WHERE kind = 'SENT') AS contacted,
                   COUNT(DISTINCT lead_id) FILTER (WHERE kind = 'REPLY') AS replies,
                   COUNT(DISTINCT lead_id) FILTER (WHERE kind IN ('REPLY', 'AUTO'))
                       AS any_reply,
                   COUNT(DISTINCT lead_id) FILTER (WHERE kind = 'BOUNCE') AS bounces,
                   COUNT(DISTINCT lead_id) FILTER (WHERE kind = 'OPEN') AS opens,
                   COUNT(DISTINCT lead_id) FILTER (WHERE kind = 'UNSUBSCRIBE')
                       AS unsubscribes
            FROM dated
            GROUP BY GROUPING SETS ((is_current){sets})
            """
        ),
        params,
    ).mappings()
    counts = Counts(MetricTotals(), MetricTotals(), {g: {} for g in group_by})
    for row in rows:
        group = grouped_by.get(int(row["grouped"]))
        if group is None:
            if row["is_current"]:
                counts.current = _totals(row)
            else:
                counts.previous = _totals(row)
        elif row["is_current"] and row[group] is not None:
            key = days[row["day"] - 1] if group == "day" else row[group]
            counts.groups[group][key] = _totals(row)
    return counts


def sent_since(session: Session, workspace_id: UUID, since: datetime) -> dict[UUID, int]:
    """Emails sent (as in `MetricTotals.sent`) by mailbox."""
    rows = session.execute(
        text(
            """
            SELECT mailbox_id, COUNT(*) FROM public.messages
            WHERE workspace_id = :ws AND purpose = 'CAMPAIGN' AND status = 'SENT'
              AND accepted_at >= :since
            GROUP BY mailbox_id
            """
        ),
        {"ws": str(workspace_id), "since": since},
    ).all()
    return {row[0]: int(row[1]) for row in rows}
