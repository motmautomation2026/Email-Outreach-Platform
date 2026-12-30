# ruff: noqa: E501 -- one table row per line.
"""I-122: a mailbox's daily limit counts per calendar day of the workspace's timezone.
The planner, the send-time limiter and the recovery rebuild use the same rule."""

from __future__ import annotations

import random
import uuid
from collections import Counter
from datetime import UTC, date, datetime, time, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import fakeredis
import pytest

from app.modules.campaigns.pacing import (
    DuePlanner,
    MailboxPacing,
    ReplanPlanner,
    _window_pattern,
    pacing_from_policies,
)
from app.modules.campaigns.scheduling import WindowCalendar, project_into_window
from app.modules.rate_limit.limiter import RedisRateLimiter
from app.modules.rate_limit.schemas import (
    RateLimitDenied,
    RatePolicySpec,
    RateReservationRequest,
    RateScopeKind,
)
from app.modules.rate_limit.slots import (
    SLOT_MARGIN,
    DayCap,
    burst_limit,
    local_day,
    next_free_slot,
    policy_caps,
)
from tests.test_rate_controller import _controller

IST = "Asia/Kolkata"
DAY = timedelta(days=1)
MINUTE = timedelta(minutes=1)
CAMPAIGN = uuid.UUID(int=122)
MAILBOX = uuid.UUID(int=7)
DEFAULT = MailboxPacing(50, 60)


def local(zone: str, *parts: int) -> datetime:
    return datetime(*parts, tzinfo=ZoneInfo(zone)).astimezone(UTC)


def policy(limit: int, zone: str = IST, *, kind: str = "CALENDAR_DAY", spacing: int = 0) -> RatePolicySpec:
    return RatePolicySpec(
        kind=RateScopeKind.MAILBOX, source_id="p", scope_key="mb", unit="MESSAGE",
        window_seconds=86_400, limit_value=limit, min_spacing_seconds=spacing,
        window_kind=kind, timezone=zone,
    )  # fmt: skip


@pytest.fixture
def client() -> fakeredis.FakeStrictRedis:
    c = fakeredis.FakeStrictRedis(decode_responses=True)
    c.set("rl:generation", "1")
    c.set("rl:status", "READY")
    return c


def reserve(client, at: datetime, *policies: RatePolicySpec, recipients: int = 1):
    with patch("app.modules.rate_limit.limiter.time.time", return_value=at.timestamp()):
        return RedisRateLimiter(client=client).reserve(
            RateReservationRequest(message_id="m", policies=policies, recipients=recipients),
            expected_generation=1,
        )


def refused(client, at: datetime, *policies: RatePolicySpec, **kwargs) -> float:
    """Seconds the limiter asks to wait; fails when it grants instead."""
    with pytest.raises(RateLimitDenied) as denied:
        reserve(client, at, *policies, **kwargs)
    return denied.value.denial.retry_after_seconds


class TestTheDay:
    def test_it_runs_from_local_midnight_to_local_midnight(self) -> None:
        start, end = local_day(datetime(2026, 12, 30, 18, 29, tzinfo=UTC), IST)  # 23:59 in India
        assert (start, end) == (local(IST, 2026, 12, 30), local(IST, 2026, 12, 31))
        assert local_day(end, IST)[0] == end

    def test_a_clock_change_makes_it_23_or_25_hours(self) -> None:
        for day, hours in ((date(2026, 3, 8), 23), (date(2026, 11, 1), 25)):
            start, end = local_day(datetime(day.year, day.month, day.day, 17, tzinfo=UTC), "America/New_York")
            assert end - start == timedelta(hours=hours)


class TestTheLimiter:
    @pytest.mark.parametrize("zone", [IST, "America/New_York", "UTC", "Pacific/Auckland"])
    def test_the_limit_resets_at_local_midnight(self, client, zone: str) -> None:
        evening, midnight = local(zone, 2026, 12, 30, 20), local(zone, 2026, 12, 31)
        for i in range(10):
            reserve(client, evening + i * MINUTE, policy(10, zone))
        assert refused(client, evening + timedelta(hours=1), policy(10, zone)) == 3 * 3600
        assert refused(client, midnight - timedelta(seconds=1), policy(10, zone)) == 1
        reserve(client, midnight, policy(10, zone))

    def test_yesterdays_late_emails_do_not_hold_back_this_morning(self, client) -> None:
        """The I-121 problem: at 50/50 each email waited for yesterday's to turn 24 h old."""
        for hour in (15, 16, 17):
            reserve(client, local(IST, 2026, 12, 29, hour), policy(3))
        reserve(client, local(IST, 2026, 12, 30, 9), policy(3))

    def test_never_over_120_percent_in_any_24_hours_and_it_is_logged(self, client, caplog) -> None:
        for i in range(10):
            reserve(client, local(IST, 2026, 12, 30, 23, i), policy(10))
        for i in range(2):
            reserve(client, local(IST, 2026, 12, 31, 0, i), policy(10))
        assert not caplog.records
        # 12 in the last 24 h: the 13th waits until the first is 24 hours old.
        wait = refused(client, local(IST, 2026, 12, 31, 0, 5), policy(10))
        assert wait == timedelta(hours=22, minutes=55).total_seconds()
        assert "MAILBOX_24H_GUARD" in caplog.text
        reserve(client, local(IST, 2026, 12, 31, 23, 0), policy(10))

    def test_campaigns_that_share_a_mailbox_share_its_day(self, client) -> None:
        def of(campaign: str) -> RatePolicySpec:
            return RatePolicySpec(
                kind=RateScopeKind.CAMPAIGN, source_id=campaign, scope_key=campaign,
                unit="MESSAGE", window_seconds=86_400, limit_value=100,
            )  # fmt: skip

        at = local(IST, 2026, 12, 30, 9)
        for i in range(4):
            reserve(client, at + i * MINUTE, policy(4), of("ab"[i % 2]))
        for campaign in "ab":
            refused(client, at + timedelta(hours=5), policy(4), of(campaign))

    def test_every_recipient_counts_and_a_release_gives_them_back(self, client) -> None:
        at = local(IST, 2026, 12, 30, 9)
        reservation = reserve(client, at, policy(4), recipients=3)
        refused(client, at, policy(4), recipients=2)
        with patch("app.modules.rate_limit.limiter.time.time", return_value=at.timestamp()):
            RedisRateLimiter(client=client).release(reservation.reservation_id)
        reserve(client, at, policy(4), recipients=4)

    def test_a_rolling_limit_is_still_rolling(self, client) -> None:
        at = local(IST, 2026, 12, 30, 23)
        reserve(client, at, policy(1, kind="ROLLING"))
        assert refused(client, at + timedelta(hours=2), policy(1, kind="ROLLING")) == 22 * 3600

    def test_switching_the_kind_keeps_what_was_counted(self, client) -> None:
        """The migration runs while emails are sent: no reset, no rebuild needed."""
        at = local(IST, 2026, 12, 30, 9)
        for i in range(3):
            reserve(client, at + i * MINUTE, policy(3, kind="ROLLING"))
        assert refused(client, at + timedelta(hours=1), policy(3)) == 14 * 3600

    @pytest.mark.parametrize("zone", [IST, "America/New_York"])
    def test_the_rebuild_after_a_restart_counts_the_same_day(self, client, zone: str) -> None:
        controller, repository = _controller(client)
        repository.list_open_tenant_policies.return_value = [
            {"id": "p", "kind": "MAILBOX", "workspace_id": "w", "campaign_id": None, "mailbox_id": "mb",
             "window_seconds": 86_400, "window_kind": "CALENDAR_DAY"}
        ]  # fmt: skip
        midnight = local(zone, 2026, 12, 30)
        sent = [midnight - timedelta(hours=h) for h in (1, 2)] + [midnight + timedelta(hours=h) for h in (9, 10)]
        repository.list_recent_capacity_debit_scopes.return_value = [
            {"rate_scope_id": None, "tenant_rate_policy_id": "p", "unit": "MESSAGE", "quantity": 1,
             "authorized_at": at, "window_kind": "CALENDAR_DAY", "reservation_id": f"r{i}"}
            for i, at in enumerate(sent)
        ]  # fmt: skip
        controller.bootstrap()

        now = midnight + timedelta(hours=11)
        reserve(client, now, policy(5, zone))  # 2 today, 4 in 24 hours: room for 5 a day
        reserve(client, now, policy(5, zone))
        assert refused(client, now, policy(4, zone)) == 13 * 3600  # 4 today


class TestSlots:
    def slot(self, at: datetime, taken, limit: int = 3, units: int = 1) -> datetime:
        return next_free_slot(
            at, taken=taken, caps=policy_caps("CALENDAR_DAY", 86_400, limit, IST), spacing=MINUTE, units=units
        )

    def test_a_full_day_waits_for_midnight(self) -> None:
        nine = local(IST, 2026, 12, 30, 9)
        taken = [(nine + i * timedelta(hours=1), 1) for i in range(3)]
        assert self.slot(nine + timedelta(hours=5), taken[:2]) == nine + timedelta(hours=5)
        assert self.slot(nine + timedelta(hours=5), taken) == local(IST, 2026, 12, 31)
        assert self.slot(nine, taken[:2], units=2) == local(IST, 2026, 12, 31)

    def test_seconds_before_midnight_belong_to_the_next_day(self) -> None:
        midnight = local(IST, 2026, 12, 31)
        assert self.slot(midnight - timedelta(seconds=5), []) == midnight

    def test_a_planned_email_later_today_keeps_its_place(self) -> None:
        nine = local(IST, 2026, 12, 30, 9)
        later = [(nine + timedelta(hours=h), 1) for h in (6, 7, 8)]
        assert self.slot(nine, later).astimezone(ZoneInfo(IST)).date() == date(2026, 12, 31)

    def test_the_24_hour_guard_is_planned_around_too(self) -> None:
        late = [(local(IST, 2026, 12, 30, 23, i), 1) for i in range(0, 50, 5)]
        after = [(local(IST, 2026, 12, 31, 0, i), 1) for i in (0, 5)]
        at = self.slot(local(IST, 2026, 12, 31, 0, 10), late + after, limit=10)
        assert at == late[0][0] + DAY + SLOT_MARGIN

    def test_caps_per_kind(self) -> None:
        assert [burst_limit(n) for n in (1, 5, 10, 50)] == [2, 6, 12, 60]
        assert policy_caps("CALENDAR_DAY", 86_400, 50, IST)[0] == DayCap(IST, 50)
        assert len(policy_caps("ROLLING", 86_400, 50, IST)) == 1


def calendar(zone: str, start: datetime, opens: time = time(9), closes: time = time(17), weekdays: int = 127):
    return WindowCalendar(start, timezone=zone, weekday_set=weekdays, window_start_local=opens, window_end_local=closes)


def rows(limit: int, kind: str = "CALENDAR_DAY", spacing: int = 60) -> list[dict]:
    return [{"window_seconds": 86_400, "window_kind": kind, "limit_value": limit, "min_spacing_seconds": spacing}]


def plan(cal: WindowCalendar, limit: int, days: int, *, zone: str = IST, mailbox: int = 7, cap: int | None = None,
         kind: str = "CALENDAR_DAY") -> list[datetime]:  # fmt: skip
    key = uuid.UUID(int=mailbox)
    planner = DuePlanner(
        cal, mailbox_count=1, campaign_daily_limit=limit, timezone=zone, default=DEFAULT, campaign_id=CAMPAIGN,
        pacing_by_mailbox={key: pacing_from_policies(rows(cap or limit, kind), DEFAULT)},
    )  # fmt: skip
    return [planner.due_at(mailbox_id=key, capture_ordinal=i + 1) for i in range(limit * days)]


def shifted_share(limit: int, *, mailboxes: int = 20, days: int = 20, kind: str = "CALENDAR_DAY") -> float:
    """The I-121 simulation: the share of emails moved off their random time."""
    moved = 0
    for mailbox in range(mailboxes):
        cal = calendar(IST, local(IST, 2026, 3, 2, 8))
        times = plan(cal, limit, days, mailbox=mailbox, kind=kind)
        for day in range(days):
            seed = f"{CAMPAIGN}:{uuid.UUID(int=mailbox)}"
            pattern = _window_pattern(cal, day, count=limit, min_spacing=60, seed=seed)
            for at, offset in zip(times[day * limit :], pattern, strict=False):
                moved += abs((at - cal.window(day)[0]).total_seconds() - offset) > 1
    return moved / (mailboxes * days * limit)


class TestTheRandomTimesSurvive:
    def test_mailbox_limit_equal_to_the_campaign_limit(self) -> None:
        assert shifted_share(50, kind="ROLLING") > 0.8  # what I-121 measured
        assert shifted_share(50) < 0.02
        assert shifted_share(100) < 0.02

    def test_two_days_are_not_copies(self) -> None:
        times = plan(calendar(IST, local(IST, 2026, 3, 2, 8)), 50, 5)
        same = sum(abs((b - a) - DAY) < MINUTE for a, b in zip(times, times[50:], strict=False))
        assert same / 200 < 0.2


# (campaign timezone, workspace timezone): the second and third windows cross the
# workspace's midnight.
ZONES = [(IST, IST), ("America/New_York", IST), (IST, "America/New_York"), ("America/New_York", "America/New_York")]


class TestPlannerAndLimiterAgree:
    @pytest.mark.parametrize(("campaign_zone", "zone"), ZONES)
    @pytest.mark.parametrize("limit", [1, 5, 50, 200])
    def test_no_planned_email_is_refused(self, client, campaign_zone: str, zone: str, limit: int) -> None:
        # Over the US clock change of 8 March, 8:00-20:00, every day.
        cal = calendar(campaign_zone, local(campaign_zone, 2026, 3, 5, 7), time(8), time(20))
        times = plan(cal, limit, 7, zone=zone)
        rng = random.Random(1)
        for at in times:  # a few seconds late, as the scheduler and the queue make it
            reserve(client, at + timedelta(seconds=rng.uniform(0, 10)), policy(limit, zone, spacing=45))
        per_day = Counter(at.astimezone(ZoneInfo(zone)).date() for at in times)
        assert max(per_day.values()) <= limit
        assert len(times) == 7 * limit
        assert times[-1] < cal.window(7)[0]  # still 7 sending days: the limit is used in full

    @pytest.mark.parametrize(("campaign_zone", "zone"), ZONES)
    def test_two_resumed_campaigns_fill_a_shared_mailbox_exactly(self, client, campaign_zone: str, zone: str) -> None:
        now = local(campaign_zone, 2026, 3, 2, 10)
        window = {"timezone": campaign_zone, "weekday_set": 127, "window_start_local": time(8), "window_end_local": time(20)}
        emails: list = [(now - timedelta(minutes=5 * i), 1, False) for i in range(1, 9)]  # sent today
        for campaign in (1, 2):
            planner = ReplanPlanner(
                WindowCalendar(now, **window),
                project=lambda at: project_into_window(at, **window),
                mailbox_count=1, campaign_daily_limit=20, policies={MAILBOX: rows(30)}, default=DEFAULT,
                recipients=1, emails={MAILBOX: emails}, campaign_id=uuid.UUID(int=campaign), timezone=zone,
            )  # fmt: skip
            mine = [planner.place(MAILBOX, earliest=now, units=1, message_id=str(i)) for i in range(60)]
            per_day = Counter(at.astimezone(ZoneInfo(zone)).date() for at in mine)
            assert max(per_day.values()) <= 20  # the campaign's own limit, on the same day
            emails = [*emails, *((at, 1, False) for at in mine)]
        for at, _, _ in sorted(emails):
            reserve(client, at, policy(30, zone, spacing=0))
