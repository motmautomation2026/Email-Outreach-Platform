# ruff: noqa: E402, E501 -- imports follow importorskip; long lines are SQL.
"""Migration 0063 and daily limits per calendar day (I-122) on a REAL PostgreSQL: the
same code sends, counts, rebuilds and saves limits before and after the migration.
The provider is a fake and Redis is fakeredis: nothing leaves this machine."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import fakeredis
import pytest

pytest.importorskip("pgserver")
psycopg = pytest.importorskip("psycopg")

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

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


def save_and_reconnect(session_factory, w) -> None:
    for role in ("app_api", "app_connection"):
        with session_factory() as s:
            s.execute(text(f"SET LOCAL ROLE {role}"))
            s.execute(
                text("SELECT set_config('app.user_id', :u, true), set_config('app.workspace_id', :w, true)"),
                {"u": str(w.manager), "w": str(w.ws)},
            )
            if role == "app_api":
                MailboxLimitsService(s).set(
                    SimpleNamespace(workspace_id=w.ws, user_id=w.manager),
                    w.mailbox_id,
                    MailboxLimitsIn(daily_cap=30, min_spacing_seconds=45),
                )
            else:
                insert_default_mailbox_limit(s, workspace_id=w.ws, mailbox_id=w.mailbox_id)
            s.commit()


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
    saved = seed_world(su, running=False, members=1)
    save_and_reconnect(session_factory, saved)
    [(saved_id, *saved_values)] = limits(su, saved.mailbox_id)
    assert saved_values == ["ROLLING", 86400, 30, 45]  # one row, whatever saved it

    # The new code before the migration: still a rolling limit, and it sends.
    assert send(session_factory, su, w, first, redis, monkeypatch).outcome == "SENT"
    assert debit(su, first)[0:3] == ("ROLLING", None, None)
    hourly, daily = limits(su, w.mailbox_id)

    apply_range(uri, 63, 63)
    apply_range(uri, 63, 63)  # applying it twice changes nothing

    after = limits(su, w.mailbox_id)
    assert after == [hourly, (daily[0], "CALENDAR_DAY", *daily[2:])]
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

    # Saving a limit or reconnecting still changes the one row, never adds a second.
    save_and_reconnect(session_factory, saved)
    assert limits(su, saved.mailbox_id) == [(saved_id, "CALENDAR_DAY", 86400, 30, 45)]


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
