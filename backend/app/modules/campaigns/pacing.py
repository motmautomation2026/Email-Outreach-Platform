"""Spread a campaign's first emails over time so no mailbox is asked to send
more than its daily cap.

Until this, every message of a campaign got the same due time (the activation
start), so a 5,000-lead campaign tried to send all 5,000 in the first minute and
the send-time limiter refused almost all of them. Here each message gets its own
time, planned once when the campaign is rendered:

    place of the message in its mailbox's own queue
        -> which sending window (day) and which place inside it
        -> a time inside that window, at least the mailbox's spacing apart

The times of a day look like a person's (I-121): random gaps, breaks, and a random
start and end (`_day_pattern`). They are random but fixed: the seed is the campaign,
the mailbox and the day, so another mailbox or day looks different and planning the
same day again gives the same times.

The place comes from the audience member's stable `capture_ordinal`, using the
same round-robin that picks the mailbox, so a retried or concurrent render chunk
always computes the same time for the same message.

Everything here is pure: no database, no clock.
"""

from __future__ import annotations

import random
from bisect import bisect_left, insort
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import lru_cache
from itertools import accumulate
from typing import Any
from uuid import UUID

from app.modules.campaigns.scheduling import WindowCalendar
from app.modules.rate_limit.policy_service import MIN_CAP_WINDOW_SECONDS
from app.modules.rate_limit.slots import (
    SLOT_MARGIN,
    burst_limit,
    local_day,
    next_free_slot,
    policy_caps,
)

_SECONDS_PER_DAY = 86_400
# The first email of a day leaves this long after the window opens, and at least as
# much stays free before it closes. Less when the window is too short for its emails.
_DAY_EDGE_SECONDS = (300.0, 2700.0)
_BREAK_CHANCE = 1 / 8
# A follow-up whose wait ends inside the window leaves up to this much later.
_FOLLOW_UP_DELAY_SECONDS = 1800.0


@dataclass(frozen=True)
class MailboxPacing:
    daily_cap: int
    min_spacing_seconds: int
    # The most in any 24 hours. None: what a calendar-day limit allows.
    any_24h: int | None = None


def daily_equivalent(limit_value: int, window_seconds: int) -> int:
    """A cap over any window of an hour or more, as messages per day (rounded down)."""
    return max(1, limit_value * _SECONDS_PER_DAY // window_seconds)


def pacing_from_policies(
    policies: Iterable[Mapping[str, Any]],
    default: MailboxPacing,
    recipients: int = 1,
) -> MailboxPacing:
    """One mailbox's pacing from its MAILBOX policy rows.

    Only windows of an hour or more count as a cap (a short window paces, it does
    not cap). The tightest cap wins; spacing is the largest any row asks for. A
    mailbox with no cap row gets `default` here. At send time such a mailbox is
    refused instead, so this only decides how widely its messages are spread.
    A mailbox cap counts recipients (ADR-0027 D7): with CC/BCC each email uses
    `recipients` of it, so fewer emails fit in a day.
    """
    per_email = max(1, recipients)
    caps: list[int] = []
    any_24h: list[int] = []
    spacing = 0
    for row in policies:
        spacing = max(spacing, int(row.get("min_spacing_seconds") or 0))
        window = int(row["window_seconds"])
        if window >= MIN_CAP_WINDOW_SECONDS:
            cap = daily_equivalent(int(row["limit_value"]), window)
            caps.append(cap)
            calendar_day = row["window_kind"] == "CALENDAR_DAY"
            any_24h.append(burst_limit(cap) if calendar_day else cap)
    if not caps:
        return MailboxPacing(
            max(1, default.daily_cap // per_email),
            max(spacing, default.min_spacing_seconds),
            max(1, burst_limit(default.daily_cap) // per_email),
        )
    return MailboxPacing(
        max(1, min(caps) // per_email), spacing, max(1, min(any_24h) // per_email)
    )


def per_mailbox_daily(
    mailbox_cap: int, campaign_daily_limit: int | None, mailbox_count: int
) -> int:
    """How many first emails one mailbox should send per day for this campaign.

    The campaign's own `daily_limit` is a total across its mailboxes, so each
    carries an equal share (rounded up). The mailbox's own cap is never exceeded.
    """
    cap = max(1, mailbox_cap)
    if campaign_daily_limit is None or campaign_daily_limit <= 0:
        return cap
    share = -(-campaign_daily_limit // max(1, mailbox_count))
    return max(1, min(cap, share))


def queue_position(capture_ordinal: int, mailbox_count: int) -> int:
    """0-based place of a recipient in its own mailbox's queue.

    Mailbox assignment is `(ordinal - 1) % n` (assign_mailbox_for_recipient), so
    one mailbox's recipients are ordinals m, m+n, m+2n, ... and this is 0, 1, 2,
    ... for them. Ordinals of members that were not accepted leave gaps, which
    only means a few slots stay empty.
    """
    return max(0, capture_ordinal - 1) // max(1, mailbox_count)


def _gap_factor(rng: random.Random) -> float:
    """One gap as a share of the average gap; the mean over many is 1."""
    if rng.random() < _BREAK_CHANCE:
        return rng.uniform(2.0, 4.0)
    # 0.3-2.0, most of them a little under the average (the breaks make up for it).
    return 0.3 + 1.7 * rng.betavariate(2, 6)


@lru_cache(maxsize=1024)
def _day_pattern(
    seed: str, length: float, elapsed: float, count: int, min_spacing: int
) -> tuple[float, ...]:
    """`count` send times of one mailbox day, in seconds from now or from the window's
    opening, whichever is later. `length` is what is left of the window and `elapsed`
    how long it has been open.

    Gaps that do not fit are compressed, never below `min_spacing`. If even that does
    not fit, the last emails pile up at the end and the send-time limiter spaces them.
    """
    rng = random.Random(seed)
    margin = SLOT_MARGIN.total_seconds()
    # The slots' margin, or less when the window is that full: some room stays random.
    floor = min_spacing + max(0.0, min(margin, (length / count - min_spacing) / 2))
    spare = max(0.0, length - count * floor)
    latest = min(_DAY_EDGE_SECONDS[1], 0.3 * spare)
    earliest = min(_DAY_EDGE_SECONDS[0], latest / 3)
    lead, tail = rng.uniform(earliest, latest), rng.uniform(earliest, latest)
    if elapsed > 0:
        lead = min(0.3 * spare, max(lead - elapsed, rng.uniform(5, 60)))

    room = length - lead - tail
    average = room / count
    gaps = [
        max(floor, average * _gap_factor(rng)) + rng.uniform(0, 20)
        for _ in range(count - 1)
    ]
    least = floor * len(gaps)
    if sum(gaps) > room:
        keep = max(0.0, room - least) / (sum(gaps) - least)
        gaps = [floor + (gap - floor) * keep for gap in gaps]
    return tuple(
        min(at, max(0.0, length - 1)) for at in accumulate(gaps, initial=lead)
    )


def _window_pattern(
    calendar: WindowCalendar, index: int, *, count: int, min_spacing: int, seed: str
) -> tuple[float, ...]:
    start, end = calendar.window(index)
    opening = calendar.opening(index)
    return _day_pattern(
        f"{seed}:{opening.isoformat()}",
        (end - start).total_seconds(),
        (start - opening).total_seconds(),
        count,
        min_spacing,
    )


def planned_due_at(
    calendar: WindowCalendar,
    *,
    position: int,
    per_day: int,
    min_spacing_seconds: int,
    seed: str,
) -> datetime:
    """The time for the message at `position` in its mailbox's queue, `per_day`
    messages in each window (see `_day_pattern`)."""
    per_day = max(1, per_day)
    index, place = divmod(position, per_day)
    pattern = _window_pattern(
        calendar, index, count=per_day, min_spacing=min_spacing_seconds, seed=seed
    )
    return calendar.window(index)[0] + timedelta(seconds=pattern[place])


def follow_up_due(calendar: WindowCalendar, key: str) -> datetime:
    """A random time for a follow-up whose wait ends at the start of `calendar`: soon
    after it, or anywhere in the next window when it ends while the window is closed
    (else all of a weekend's follow-ups would leave at Monday's opening)."""
    start, end = calendar.window(0)
    length = (end - start).total_seconds()
    rng = random.Random(key)
    if start == calendar.opening(0):
        offset = rng.uniform(min(_DAY_EDGE_SECONDS[0], 0.1 * length), length)
    else:
        offset = rng.uniform(0, min(_FOLLOW_UP_DELAY_SECONDS, length))
    return start + timedelta(seconds=min(offset, max(0.0, length - 1)))


class DuePlanner:
    """Picks each first email's due time for one campaign activation.

    `timezone` is the workspace's: its midnight starts the mailbox's and the campaign's
    daily limits again, whatever timezone the sending window is in.

    Built once per render chunk. The same inputs give the same time for the same
    message, so a retried chunk or a second worker agrees with the first.
    """

    def __init__(
        self,
        calendar: WindowCalendar,
        *,
        mailbox_count: int,
        campaign_daily_limit: int | None,
        pacing_by_mailbox: Mapping[UUID, MailboxPacing],
        default: MailboxPacing,
        campaign_id: UUID,
        timezone: str,
    ) -> None:
        self._calendar = calendar
        self._timezone = timezone
        self._mailbox_count = max(1, mailbox_count)
        self._daily_limit = campaign_daily_limit
        self._pacing = pacing_by_mailbox
        self._default = default
        self._campaign_id = campaign_id
        self._times: dict[UUID, list[datetime]] = {}

    def due_at(self, *, mailbox_id: UUID, capture_ordinal: int) -> datetime:
        position = queue_position(capture_ordinal, self._mailbox_count)
        times = self._times.setdefault(mailbox_id, [])
        while len(times) <= position:
            times += self._next_day(mailbox_id, times)
        return times[position]

    def _next_day(self, mailbox_id: UUID, times: list[datetime]) -> list[datetime]:
        """The next window's times after `times`. An email the limits would refuse at
        its random time waits: for midnight when its day is full (a window can cross
        the workspace's midnight), or for the 24-hour limit."""
        pacing = self._pacing.get(mailbox_id, self._default)
        any_24h = pacing.any_24h or burst_limit(pacing.daily_cap)
        per_day = per_mailbox_daily(
            pacing.daily_cap, self._daily_limit, self._mailbox_count
        )
        index = len(times) // per_day
        start, end = self._calendar.window(index)
        pattern = _window_pattern(
            self._calendar,
            index,
            count=per_day,
            min_spacing=pacing.min_spacing_seconds,
            seed=f"{self._campaign_id}:{mailbox_id}",
        )
        spacing = timedelta(seconds=pacing.min_spacing_seconds)
        planned = list(times)
        for offset in pattern:
            at = start + timedelta(seconds=offset)
            if len(planned) > len(times) and at < planned[-1] + spacing:
                at = planned[-1] + spacing + SLOT_MARGIN  # that one had to wait
            if len(planned) >= any_24h:
                at = max(at, planned[-any_24h] + timedelta(days=1) + SLOT_MARGIN)
            midnight, next_midnight = local_day(at, self._timezone)
            full = len(planned) >= per_day and planned[-per_day] >= midnight
            # Seconds before midnight it would leave, and count, after it.
            if full or at + SLOT_MARGIN > next_midnight:
                at = next_midnight
            planned.append(at)
        if planned[-1] < end:
            return planned[len(times) :]
        # Waiting would leave the window: keep the day, the limiter sorts it out.
        return [start + timedelta(seconds=offset) for offset in pattern]


# How far to look for a free window before piling up in the last one. The calendar
# itself stops at ~10 years; no real backlog needs more than a few weeks of windows.
_MAX_WINDOW_SCAN = 400


# (time, recipients, belongs to the campaign being planned) of one email.
MailboxEmail = tuple[datetime, int, bool]


class ReplanPlanner:
    """Plans a resumed campaign's waiting emails again with its current settings
    (I-120), and follow-ups that became overdue. Each `place` takes the first free time
    from `earliest` that fits:

    * the campaign's daily share of the mailbox, in a human-like pattern over what is
      left of each sending window, counting what it already sent that day;
    * the mailbox's own limits and spacing, counting every email it sent in the last
      day or still has planned, of any campaign.

    `timezone` is the workspace's: both daily limits start again at its midnight.

    `emails` is that list per mailbox; the caller loads it once per batch, so the
    database is the memory between batches. Pure: no database, no clock."""

    def __init__(
        self,
        calendar: WindowCalendar,
        *,
        project: Callable[[datetime], datetime],
        mailbox_count: int,
        campaign_daily_limit: int | None,
        policies: Mapping[UUID, Sequence[Mapping[str, Any]]],
        default: MailboxPacing,
        recipients: int,
        emails: Mapping[UUID, Iterable[MailboxEmail]],
        campaign_id: UUID,
        timezone: str,
    ) -> None:
        self._calendar = calendar
        self._timezone = timezone
        self._project = project
        self._mailbox_count = mailbox_count
        self._daily_limit = campaign_daily_limit
        self._policies = policies
        self._default = default
        self._recipients = recipients
        self._campaign_id = campaign_id
        self._emails = {mailbox: sorted(rows) for mailbox, rows in emails.items()}
        self._own = {
            mailbox: [at for at, _, own in rows if own]
            for mailbox, rows in self._emails.items()
        }

    def place(
        self,
        mailbox_id: UUID,
        *,
        earliest: datetime,
        message_id: UUID | str,
        units: int | None = None,
    ) -> datetime:
        """`units`: the email's recipients; the most any email has when unknown."""
        units = self._recipients if units is None else units
        policies = self._policies.get(mailbox_id, ())
        pacing = pacing_from_policies(policies, self._default, self._recipients)
        share = per_mailbox_daily(
            pacing.daily_cap, self._daily_limit, self._mailbox_count
        )
        limits = [
            (row["window_kind"], row["window_seconds"], row["limit_value"])
            for row in policies
            if row["window_seconds"] >= MIN_CAP_WINDOW_SECONDS
        ] or [("CALENDAR_DAY", _SECONDS_PER_DAY, self._default.daily_cap)]
        caps = [cap for row in limits for cap in policy_caps(*row, self._timezone)]
        spacing = timedelta(seconds=pacing.min_spacing_seconds)
        # A calendar day can be 25 hours long.
        longest = max(timedelta(seconds=seconds) for _, seconds, _ in limits)
        reach = max(longest, timedelta(hours=25)) + 2 * SLOT_MARGIN
        emails = self._emails.setdefault(mailbox_id, [])
        own = self._own.setdefault(mailbox_id, [])

        def project(at: datetime) -> datetime:
            """Into the window, and past days on which the campaign's share is used
            (one window can lie on two days of the workspace)."""
            while True:
                at = self._project(at)
                midnight, next_midnight = local_day(at, self._timezone)
                used = bisect_left(own, next_midnight) - bisect_left(own, midnight)
                if used < share:
                    return at
                at = next_midnight

        # shortcut: a plan longer than 400 sending days piles up on the last one and
        # the limiter spaces it; raise the scan if campaigns ever run that long.
        for index in range(_MAX_WINDOW_SCAN):
            start, end = self._calendar.window(index)
            if end <= earliest:
                continue
            day_start, day_end = self._calendar.day_of(start)
            before = bisect_left(own, start) - bisect_left(own, day_start)
            planned = bisect_left(own, day_end) - bisect_left(own, start)
            if before + planned >= share:
                continue
            pattern = _window_pattern(
                self._calendar,
                index,
                count=share - before,
                min_spacing=pacing.min_spacing_seconds,
                seed=f"{self._campaign_id}:{mailbox_id}",
            )
            slot = start + timedelta(seconds=pattern[planned])
            at = max(slot, earliest)
            nearby = emails[bisect_left(emails, (at - reach, 0, False)) :]
            taken = [(time, n) for time, n, _ in nearby]
            free = next_free_slot(at, taken=taken, caps=(), spacing=spacing)
            left = share - before - planned
            if free != slot and (end - free) > 2 * left * (spacing + SLOT_MARGIN):
                # Its place is taken, or before its wait ends. With room to spare, take
                # a random free time soon after, not the first (the bare minimum gap).
                rng = random.Random(f"{message_id}:{start.date()}")
                for reach_share in range(1, 21):
                    at = free + (end - free) * rng.uniform(0, reach_share / 20)
                    if next_free_slot(at, taken=taken, caps=(), spacing=spacing) == at:
                        free = at
                        break
            at = free
            if at >= end:
                continue
            at = next_free_slot(
                at,
                taken=taken,
                caps=caps,
                spacing=spacing,
                units=units,
                project=project,
            )
            if at < end:
                break
        else:
            last = self._calendar.window(_MAX_WINDOW_SCAN - 1)[1]
            at = max(earliest, last - timedelta(seconds=1))
        insort(emails, (at, units, True))
        insort(own, at)
        return at
