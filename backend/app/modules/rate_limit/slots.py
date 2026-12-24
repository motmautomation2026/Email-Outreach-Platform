"""When a message its mailbox refused can really go: the next free slot.

A mailbox at its cap refuses every waiting message with the same "oldest send +
24 hours" hint. Rescheduling them all to that moment sends one and refuses the
rest again, for ever (I-102: dispatch generations of 57-103). Here each message
gets its own time, after the emails already sent and beside the ones already
planned. The send-time limiter stays the authority. Pure: no database, no clock.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta

# An email leaves a little after its slot (scheduler poll, queue, worker). Slots are
# this much further apart than the limits ask, or that delay alone would have the
# limiter refuse the next one.
SLOT_MARGIN = timedelta(seconds=15)


@dataclass(frozen=True)
class RollingCap:
    window: timedelta
    limit: int


def next_free_slot(
    earliest: datetime,
    *,
    taken: Iterable[tuple[datetime, int]],
    caps: Iterable[RollingCap],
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
            window = cap.window + SLOT_MARGIN
            # More units than the whole cap can never fit; ask for an empty window.
            room = cap.limit - min(units, cap.limit)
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
