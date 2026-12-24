# ruff: noqa: E501 -- one table row per line.
"""Rescheduling refused messages to successive free slots (I-102)."""

from __future__ import annotations

import heapq
from datetime import UTC, datetime, time, timedelta
from unittest.mock import patch

import fakeredis
import pytest

from app.modules.campaigns.scheduling import project_into_window
from app.modules.rate_limit.limiter import RedisRateLimiter
from app.modules.rate_limit.schemas import (
    RateLimitDenied,
    RatePolicySpec,
    RateReservationRequest,
    RateScopeKind,
)
from app.modules.rate_limit.slots import SLOT_MARGIN, RollingCap, next_free_slot

T0 = datetime(2026, 12, 24, 9, 0, tzinfo=UTC)
DAY = timedelta(days=1)
MINUTE = timedelta(minutes=1)
GAP = MINUTE + SLOT_MARGIN


def slot(earliest=T0, taken=(), limit=50, spacing=MINUTE, **kwargs) -> datetime:
    caps = [RollingCap(DAY, limit)]
    return next_free_slot(earliest, taken=taken, caps=caps, spacing=spacing, **kwargs)


def test_an_idle_mailbox_uses_the_earliest_time() -> None:
    assert slot() == T0


def test_it_keeps_the_spacing_from_what_is_before_and_after() -> None:
    assert slot(taken=[(T0 - timedelta(seconds=10), 1)]) == T0 - timedelta(seconds=10) + GAP
    assert slot(taken=[(T0 + timedelta(seconds=30), 1)]) == T0 + timedelta(seconds=30) + GAP


def test_a_gap_between_planned_emails_is_used() -> None:
    taken = [(T0, 1), (T0 + 10 * MINUTE, 1)]
    assert slot(taken=taken) == T0 + GAP


def test_waiting_messages_get_successive_slots() -> None:
    taken: list = []
    for _ in range(5):
        taken.append((slot(taken=taken), 1))
    assert [at for at, _ in taken] == [T0 + i * GAP for i in range(5)]


def test_a_full_cap_waits_for_the_next_unused_expiry() -> None:
    sent = [(T0 - DAY + i * timedelta(hours=1), 1) for i in range(1, 4)]
    first = slot(taken=sent, limit=3)
    second = slot(taken=[*sent, (first, 1)], limit=3)
    assert first == sent[0][0] + DAY + SLOT_MARGIN
    assert second == sent[1][0] + DAY + SLOT_MARGIN


def test_it_does_not_take_the_place_of_an_email_planned_later() -> None:
    # 2 a day: one sent 23 h ago, one planned in 30 min. Going now would make three
    # inside the 24 h ending at the planned one.
    sent, planned = T0 - timedelta(hours=23), T0 + timedelta(minutes=30)
    at = slot(taken=[(sent, 1), (planned, 1)], limit=2)
    assert at == sent + DAY + SLOT_MARGIN


def test_cc_recipients_need_that_many_units() -> None:
    sent = [(T0 - DAY + i * timedelta(hours=1), 1) for i in range(1, 5)]
    assert slot(taken=sent, limit=4, units=3) == sent[2][0] + DAY + SLOT_MARGIN


def test_more_units_than_the_cap_still_ends() -> None:
    sent = [(T0 - timedelta(hours=1), 1)]
    assert slot(taken=sent, limit=2, units=5) == sent[0][0] + DAY + SLOT_MARGIN


def test_slots_stay_inside_the_sending_window() -> None:
    def project(at: datetime) -> datetime:
        return project_into_window(
            at, timezone="UTC", weekday_set=127,
            window_start_local=time(9), window_end_local=time(17),
        )  # fmt: skip

    end = T0.replace(hour=16, minute=59)
    first = slot(end, project=project)
    second = slot(end, taken=[(first, 1)], project=project)
    third = slot(end, taken=[(first, 1), (second, 1)], project=project)
    assert (first, second, third) == (end, T0 + DAY, T0 + DAY + GAP)


def test_a_large_backlog_is_placed_quickly_enough_to_do_per_message() -> None:
    taken = [(T0 + i * timedelta(minutes=9), 1) for i in range(5000)]
    at = slot(taken=taken, limit=160)
    assert at > T0


@pytest.mark.parametrize(("backlog", "cap"), [(120, 50), (30, 200)])
def test_each_refused_message_is_claimed_about_once_more(backlog: int, cap: int) -> None:
    """The whole loop against the real limiter script: an overdue backlog, every
    message claimed when due and a few seconds late. Before I-102 all but one
    message was refused again at every freed slot."""
    client = fakeredis.FakeStrictRedis(decode_responses=True)
    client.set("rl:generation", "1")
    client.set("rl:status", "READY")
    limiter = RedisRateLimiter(client=client)
    policy = RatePolicySpec(
        kind=RateScopeKind.MAILBOX, source_id="p", scope_key="mb", unit="MESSAGE",
        window_seconds=86400, limit_value=cap, min_spacing_seconds=60,
    )  # fmt: skip
    due = [(T0 - timedelta(hours=1), i) for i in range(backlog)]
    heapq.heapify(due)
    claims = [0] * backlog
    sent: list[datetime] = []
    now = T0
    while due:
        at, i = heapq.heappop(due)
        delay = timedelta(seconds=(i * 7) % 11)  # poll + queue + worker, up to 10 s
        now = max(now + timedelta(seconds=0.05), at + delay)
        claims[i] += 1
        with patch("app.modules.rate_limit.limiter.time.time", return_value=now.timestamp()):
            try:
                limiter.reserve(
                    RateReservationRequest(message_id=str(i), policies=(policy,)),
                    expected_generation=1,
                )
                sent.append(now)
            except RateLimitDenied as exc:
                hint = max(30.0, exc.denial.retry_after_seconds or 0)
                taken = [(d, 1) for d, _ in due if d > now]
                taken += [(u, 1) for u in limiter.rolling_usage(policy)]
                heapq.heappush(
                    due, (slot(now + timedelta(seconds=hint), taken, limit=cap), i)
                )

    assert len(sent) == backlog
    assert max(claims) <= 2  # refused once, then sent
    for i, at in enumerate(sent):
        assert i == 0 or at - sent[i - 1] >= MINUTE
        assert sum(1 for other in sent if at - DAY < other <= at) <= cap


def test_usage_lists_one_entry_per_recipient_unit() -> None:
    client = fakeredis.FakeStrictRedis(decode_responses=True)
    client.set("rl:generation", "1")
    client.set("rl:status", "READY")
    limiter = RedisRateLimiter(client=client)
    policy = RatePolicySpec(
        kind=RateScopeKind.MAILBOX, source_id="p", scope_key="mb", unit="MESSAGE",
        window_seconds=86400, limit_value=50,
    )  # fmt: skip
    request = RateReservationRequest(message_id="m", recipients=3, policies=(policy,))
    limiter.reserve(request, expected_generation=1)
    assert len(limiter.rolling_usage(policy)) == 3
