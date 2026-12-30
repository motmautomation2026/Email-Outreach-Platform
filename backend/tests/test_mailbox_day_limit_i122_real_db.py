# ruff: noqa: E402, E501 -- imports follow importorskip; long lines are SQL.
"""Migration 0063 and daily limits per calendar day (I-122) on a REAL PostgreSQL: the
same code sends, counts, rebuilds and saves limits before and after the migration.
The provider is a fake and Redis is fakeredis: nothing leaves this machine."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import fakeredis
import pytest

pytest.importorskip("pgserver")
psycopg = pytest.importorskip("psycopg")

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.api.deps import WorkspaceContext
from app.api.v1.workspaces import get_workspace
from app.modules.campaigns.worker_repository import CampaignWorkerRepository
from app.modules.rate_limit.controller import RateController
from app.modules.rate_limit.limiter import RedisRateLimiter
from app.modules.rate_limit.policy_service import (
    MailboxLimitsIn,
    MailboxLimitsService,
    insert_default_mailbox_limit,
)
from app.modules.rate_limit.repository import RatePolicyRepository
from app.modules.rate_limit.slots import local_day
from tests import test_campaign_pause_safety_real_db as sending
from tests.support.pause_support import add_message, world
from tests.support.real_pg import apply_range, throwaway_database
from tests.support.real_seed import seed_world
from tests.test_cc_bcc_send_real_db import ready_to_send
from tests.test_same_thread_real_db import replica

pytestmark = pytest.mark.filterwarnings("ignore")

# A zone where it is about noon now, so no test runs across its midnight.
ZONE = f"Etc/GMT{datetime.now(UTC).hour - 12:+d}"


@pytest.fixture(scope="module")
def uri():
    with throwaway_database(up_to=62) as value:
        yield value


@pytest.fixture(scope="module")
def session_factory(uri):
    engine = create_engine("postgresql+psycopg://" + uri.split("://", 1)[1], future=True)
    yield sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)
    engine.dispose()


@pytest.fixture()
def su(uri):
    conn = psycopg.connect(uri, autocommit=True)
    yield conn
    conn.close()


@pytest.fixture()
def redis():
    return fakeredis.FakeStrictRedis(decode_responses=True)


def limits(su, mailbox_id) -> list[tuple]:
    return su.execute(
        "SELECT id, window_kind, window_seconds, limit_value, min_spacing_seconds "
        "FROM public.tenant_rate_policies WHERE mailbox_id=%s ORDER BY window_seconds",
        [mailbox_id],
    ).fetchall()


def ready_world(su, limit: int):
    """A campaign that may send at any hour, and its first two emails, due now."""
    w = world(su)
    su.execute(
        "UPDATE public.workspaces SET defaults = jsonb_build_object('timezone', %s::text) WHERE id=%s",
        [ZONE, w.ws],
    )
    replica(
        su,
        "UPDATE public.campaign_settings_versions SET window_start_local='00:00', "
        "window_end_local='23:59:59' WHERE id=%s",
        [w.settings_id],
    )
    first = ready_to_send(su, w)
    second = add_message(su, w, 1, due_at=datetime.now(UTC) - timedelta(minutes=5))
    su.execute("UPDATE public.tenant_rate_policies SET limit_value=%s WHERE mailbox_id=%s", [limit, w.mailbox_id])
    return w, first, second


def send(session_factory, su, w, message, redis, monkeypatch):
    """One real send: claim, reserve in Redis, authorize in PostgreSQL, fake provider."""

    def limiter(generation: int) -> RedisRateLimiter:
        redis.set("rl:generation", str(generation))
        redis.set("rl:status", "READY")
        return RedisRateLimiter(client=redis)

    monkeypatch.setattr(sending, "_limiter", limiter)
    task = sending._claim(session_factory, w, message, datetime.now(UTC))
    provider = sending.fake_provider()
    accepted = provider.send_message.return_value
    provider.send_message.return_value = replace(accepted, provider_message_id=str(message))
    return sending._execute(session_factory, su, task, provider)


def debit(su, message) -> tuple:
    """What the email counted against its mailbox's daily limit."""
    return su.execute(
        "SELECT s.window_kind, s.bucket_start_at, s.bucket_end_at, s.tenant_rate_policy_id "
        "FROM public.capacity_debit_scopes s JOIN public.capacity_debits d ON d.id = s.debit_id "
        "JOIN public.message_attempts a ON a.id = d.attempt_id "
        "JOIN public.tenant_rate_policies p ON p.id = s.tenant_rate_policy_id "
        "WHERE a.message_id=%s AND p.kind='MAILBOX' AND p.window_seconds=86400",
        [message],
    ).fetchone()


def acting(session, w, role: str) -> None:
    session.execute(text(f"SET LOCAL ROLE {role}"))
    session.execute(
        text("SELECT set_config('app.user_id', :u, true), set_config('app.workspace_id', :w, true)"),
        {"u": str(w.manager), "w": str(w.ws)},
    )


def save_limit(session_factory, w, cap: int) -> None:
    with session_factory() as s:
        acting(s, w, "app_api")
        MailboxLimitsService(s).set(
            SimpleNamespace(workspace_id=w.ws, user_id=w.manager),
            w.mailbox_id,
            MailboxLimitsIn(daily_cap=cap, min_spacing_seconds=0),
        )
        s.commit()


def test_new_code_sends_on_rolling_limits_before_0063(su, session_factory, redis, monkeypatch) -> None:
    """Between the code deploy and the migration: worker-send, the rate controller's
    rebuild, the planner's reads and the backend's limit save, all on a ROLLING row."""
    w, first, second = ready_world(su, limit=1)
    [(row_id, *_)] = limits(su, w.mailbox_id)

    assert send(session_factory, su, w, first, redis, monkeypatch).outcome == "SENT"
    assert debit(su, first) == ("ROLLING", None, None, row_id)

    redis.flushall()
    with session_factory() as s:
        RateController(s, redis_client=redis).bootstrap()
    assert send(session_factory, su, w, second, redis, monkeypatch).reason == "rate_limit_denied"
    due = su.execute("SELECT due_at FROM public.messages WHERE id=%s", [second]).fetchone()[0]
    assert timedelta(hours=23, minutes=55) < due - datetime.now(UTC) < timedelta(hours=24, minutes=5)

    with session_factory() as s:
        repo = CampaignWorkerRepository(s)
        s.execute(text("SELECT set_config('app.workspace_id', :w, true)"), {"w": str(w.ws)})
        [policy] = repo.list_mailbox_limit_policies(workspace_id=w.ws, mailbox_ids=[w.mailbox_id])[w.mailbox_id]
        assert policy["window_kind"] == "ROLLING"

    save_limit(session_factory, w, 2)
    assert limits(su, w.mailbox_id) == [(row_id, "ROLLING", 86400, 2, 0)]  # changed, not a second row
    assert send(session_factory, su, w, _due_again(su, second), redis, monkeypatch).outcome == "SENT"


def test_the_migration_on_a_live_database(uri, su, session_factory, redis, monkeypatch) -> None:
    w, first, second = ready_world(su, limit=1)
    su.execute(
        "INSERT INTO public.tenant_rate_policies (workspace_id, mailbox_id, kind, unit, window_seconds, limit_value) "
        "VALUES (%s,%s,'MAILBOX','MESSAGE',3600,20)",
        [w.ws, w.mailbox_id],
    )
    su.execute(
        "INSERT INTO public.tenant_rate_policies (workspace_id, kind, unit, window_seconds, limit_value) "
        "VALUES (%s,'WORKSPACE','MESSAGE',86400,900)",
        [w.ws],
    )
    assert send(session_factory, su, w, first, redis, monkeypatch).outcome == "SENT"
    hourly, daily = limits(su, w.mailbox_id)
    assert daily[1] == "ROLLING"

    apply_range(uri, 63, 63)
    apply_range(uri, 63, 63)  # applying it twice changes nothing

    assert limits(su, w.mailbox_id) == [hourly, (daily[0], "CALENDAR_DAY", *daily[2:])]
    assert debit(su, first) == ("ROLLING", None, None, daily[0])  # still linked
    assert su.execute(
        "SELECT window_kind FROM public.tenant_rate_policies WHERE workspace_id=%s AND kind='WORKSPACE'", [w.ws]
    ).fetchone() == ("ROLLING",)

    # Redis was not rebuilt: the email sent before the migration still uses up today.
    refused = send(session_factory, su, w, second, redis, monkeypatch)
    assert refused.reason == "rate_limit_denied"
    due = su.execute("SELECT due_at FROM public.messages WHERE id=%s", [second]).fetchone()[0]
    midnight = local_day(datetime.now(UTC), ZONE)[1]
    assert timedelta(0) <= due - midnight < timedelta(minutes=2)

    save_limit(session_factory, w, 30)  # still the one row
    assert limits(su, w.mailbox_id) == [hourly, (daily[0], "CALENDAR_DAY", 86400, 30, 0)]


def test_every_new_daily_limit_names_its_kind_and_the_default_stays_rolling(uri, su, session_factory) -> None:
    apply_range(uri, 63, 63)
    connected, saved = (seed_world(su, running=False, members=1) for _ in range(2))
    with session_factory() as s:
        acting(s, connected, "app_connection")
        insert_default_mailbox_limit(s, workspace_id=connected.ws, mailbox_id=connected.mailbox_id)
        s.commit()
    save_limit(session_factory, saved, 30)
    for w in (connected, saved):
        assert [row[1] for row in limits(su, w.mailbox_id)] == ["CALENDAR_DAY"]

    # Any other window can still leave the kind out.
    su.execute(
        "INSERT INTO public.tenant_rate_policies (workspace_id, mailbox_id, kind, unit, window_seconds, limit_value) "
        "VALUES (%s,%s,'MAILBOX','MESSAGE',3600,20)",
        [saved.ws, saved.mailbox_id],
    )
    assert limits(su, saved.mailbox_id)[0][1] == "ROLLING"


@pytest.mark.parametrize("defaults", ["{}", '{"timezone": null}'])
def test_a_workspace_without_a_timezone_uses_asia_kolkata(
    su, session_factory, redis, monkeypatch, defaults: str
) -> None:
    """Every workspace in production: limiter, debit, planner and the UI's label."""
    ist = ZoneInfo("Asia/Kolkata")
    w, first, second = ready_world(su, limit=1)
    su.execute("UPDATE public.workspaces SET defaults=%s::jsonb WHERE id=%s", [defaults, w.ws])
    su.execute("UPDATE public.tenant_rate_policies SET window_kind='CALENDAR_DAY' WHERE mailbox_id=%s", [w.mailbox_id])

    assert send(session_factory, su, w, first, redis, monkeypatch).outcome == "SENT"
    _, start, end, _ = debit(su, first)
    assert start.astimezone(ist).time() == time(0) and end - start == timedelta(days=1)

    assert send(session_factory, su, w, second, redis, monkeypatch).reason == "rate_limit_denied"
    due = su.execute("SELECT due_at FROM public.messages WHERE id=%s", [second]).fetchone()[0]
    assert due.astimezone(ist).time() < time(0, 2)  # just after midnight in India

    with session_factory() as s:
        s.execute(text("SELECT set_config('app.workspace_id', :w, true)"), {"w": str(w.ws)})
        assert CampaignWorkerRepository(s).workspace_timezone(workspace_id=w.ws) == "Asia/Kolkata"
    with session_factory() as s:
        acting(s, w, "app_api")
        shown = get_workspace(WorkspaceContext(workspace_id=w.ws, user_id=w.manager, role_code="MANAGER"), s)
        assert shown.timezone == "Asia/Kolkata"


def test_a_send_is_counted_in_its_local_day_and_a_rebuild_agrees(
    uri, su, session_factory, redis, monkeypatch
) -> None:
    apply_range(uri, 63, 63)
    w, first, second = ready_world(su, limit=1)
    su.execute("UPDATE public.tenant_rate_policies SET window_kind='CALENDAR_DAY' WHERE mailbox_id=%s", [w.mailbox_id])

    assert send(session_factory, su, w, first, redis, monkeypatch).outcome == "SENT"

    kind, start, end, _ = debit(su, first)
    assert (kind, start, end) == ("CALENDAR_DAY", *local_day(datetime.now(UTC), ZONE))

    # Redis is lost; the controller rebuilds it from the debits.
    redis.flushall()
    with session_factory() as s:
        RateController(s, redis_client=redis).bootstrap()
    assert send(session_factory, su, w, second, redis, monkeypatch).reason == "rate_limit_denied"

    # The same email yesterday does not count today.
    [key] = [k for k in redis.scan_iter("rl:b:MAILBOX:*") if redis.type(k) == "zset" and str(w.mailbox_id) in k]
    yesterday = (start - timedelta(minutes=1)).timestamp() * 1000
    redis.zadd(key, dict.fromkeys(redis.zrange(key, 0, -1), yesterday))
    assert send(session_factory, su, w, _due_again(su, second), redis, monkeypatch).outcome == "SENT"


def _due_again(su, message) -> uuid.UUID:
    replica(su, "UPDATE public.messages SET due_at = now() - interval '1 minute' WHERE id=%s", [message])
    return message


def test_the_policy_carries_the_workspace_timezone(su, session_factory) -> None:
    w, *_ = ready_world(su, limit=5)
    with session_factory() as s:
        found = RatePolicyRepository(s).resolve_applicable_policies(
            workspace_id=w.ws, campaign_id=None, mailbox_id=w.mailbox_id, provider="SMTP", provider_account_id=None
        )
        assert [p.timezone for p in found] == [ZONE]
