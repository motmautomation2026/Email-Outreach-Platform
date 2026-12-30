"""What a limit means (`policy_caps`), and the next free slot that fits it.

The planner and the send-time limiter both take their rule from here, so a planned
time is one the limiter accepts.

A mailbox at its cap refuses every waiting message with the same hint. Rescheduling
them all to that moment sends one and refuses the rest again, for ever (I-102:
dispatch generations of 57-103). Here each message gets its own time, after the
emails already sent and beside the ones already planned. The send-time limiter stays
the authority. Pure: no database, no clock.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

from app.modules.analytics.metrics import local_midnight

# An email leaves a little after its slot (scheduler poll, queue, worker). Slots are
# this much further apart than the limits ask, or that delay alone would have the
# limiter refuse the next one.
SLOT_MARGIN = timedelta(seconds=15)


@dataclass(frozen=True)
class RollingCap:
    window: timedelta
    limit: int


@dataclass(frozen=True)
class DayCap:
    """`limit` per calendar day of `timezone`, starting again at local midnight."""

    timezone: str
    limit: int


@lru_cache(maxsize=4096)
def _day_bounds(day: date, timezone: str) -> tuple[datetime, datetime]:
    return (
        local_midnight(day, timezone),
        local_midnight(day + timedelta(days=1), timezone),
    )


def local_day(at: datetime, timezone: str) -> tuple[datetime, datetime]:
    """The calendar day of `timezone` that `at` is in, midnight to midnight."""
    return _day_bounds(at.astimezone(ZoneInfo(timezone)).date(), timezone)


def burst_limit(limit: int) -> int:
    """The most a daily limit lets through in any 24 hours, over midnight: 20% more,
    rounded up."""
    return -(-limit * 6 // 5)


def policy_caps(
    window_kind: str, window_seconds: int, limit: int, timezone: str
) -> tuple[DayCap | RollingCap, ...]:
    """One limit row as the caps it stands for."""
    if window_kind == "CALENDAR_DAY":
        return (
            DayCap(timezone, limit),
            RollingCap(timedelta(days=1), burst_limit(limit)),
        )
    return (RollingCap(timedelta(seconds=window_seconds), limit),)


def next_free_slot(
    earliest: datetime,
    *,
    taken: Iterable[tuple[datetime, int]],
    caps: Iterable[DayCap | RollingCap],
    spacing: timedelta,
    units: int = 1,
    project: Callable[[datetime], datetime] = lambda at: at,
) -> datetime:
    """The first time from `earliest` that fits every cap and the spacing.

    `taken` is (time, units) of the mailbox's sent and planned emails. `project`
    moves a time into the campaign's sending window and never moves it back.
    """
    events = sorted(taken)
    times = [at for at, _ in events]
    prefix = [0]
    for _, n in events:
        prefix.append(prefix[-1] + n)
    caps = list(caps)
    gap = spacing + SLOT_MARGIN if spacing else timedelta(0)

    def later(at: datetime) -> datetime | None:
        """None if `at` fits, else a strictly later time to try."""
        if gap:
            i = bisect_left(times, at)
            if i < len(times) and times[i] < at + gap:
                return times[i] + gap
            if i and times[i - 1] > at - gap:
                return times[i - 1] + gap
        for cap in caps:
            # More units than the whole cap can never fit; ask for an empty window.
            room = cap.limit - min(units, cap.limit)
            if isinstance(cap, DayCap):
                start, midnight = local_day(at, cap.timezone)
                first, end = bisect_left(times, start), bisect_left(times, midnight)
                # Seconds before midnight it would leave, and count, after it.
                if prefix[end] - prefix[first] > room or at + SLOT_MARGIN > midnight:
                    return midnight
                continue
            window = cap.window + SLOT_MARGIN
            first, end = bisect_right(times, at - window), bisect_right(times, at)
            if prefix[end] - prefix[first] > room:
                while prefix[end] - prefix[first] > room:
                    first += 1
                return times[first - 1] + window
            # A slot here must not take the place of an email planned after it.
            for j in range(bisect_left(times, at + window) - 1, end - 1, -1):
                used = (
                    prefix[bisect_right(times, times[j])]
                    - prefix[bisect_right(times, times[j] - window)]
                )
                if room < used <= cap.limit:
                    return times[j]
        return None

    at = project(earliest)
    while (moved := later(at)) is not None:
        at = project(moved)
    return at
