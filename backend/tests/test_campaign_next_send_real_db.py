"""SCRUM-169: the campaign page says when it sends next and why, read as app_api on
a Supabase-like PostgreSQL. `now` is fixed so the answers do not depend on the clock."""

# ruff: noqa: E402
from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

pytest.importorskip("pgserver")
psycopg = pytest.importorskip("psycopg")

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.api.deps import WorkspaceContext
from app.db.context import set_transaction_context
from app.db.read_together import read_together
from app.modules.campaigns.next_send import campaign_next_send
from app.modules.campaigns.service import CampaignService
from tests.support.real_pg import MIGRATOR, as_user, throwaway_database
from tests.support.real_seed import _insert, seed_world

pytestmark = pytest.mark.filterwarnings("ignore")

NOON = datetime(2026, 12, 29, 12, tzinfo=UTC)  # inside the seed's 09:00-17:00 UTC
EVENING = NOON + timedelta(hours=8)
NEXT_MORNING = datetime(2026, 12, 30, 9, tzinfo=UTC)
RENDERED = {
    "rendered_at": NOON,
    "anchor_at": NOON,
    "content_subject": "Quick idea",
    "content_body_html": "<p>Hi</p>",
    "content_digest": "a" * 64,
    "frozen_destination": "lead0@target0.test",
    "frozen_sender_address": "sender@acme.test",
}


@pytest.fixture(scope="module")
def uri():
    with throwaway_database(supabase_like=True) as value:
        yield value


@pytest.fixture(scope="module")
def session_factory(uri):
    login = as_user(uri, MIGRATOR)
    engine = create_engine("postgresql+psycopg://" + login.split("://", 1)[1])
    yield sessionmaker(bind=engine)
    engine.dispose()


@pytest.fixture()
def su(uri):
    conn = psycopg.connect(uri, autocommit=True)
    conn.execute("SET session_replication_role = replica")
    yield conn
    conn.close()


@pytest.fixture()
def world(su):
    """A running campaign: usable mailbox (daily limit 2), one email due at 13:00."""
    w = seed_world(su, campaign_type="STANDARD")
    su.execute("SET session_replication_role = replica")
    su.execute(
        "UPDATE mailboxes SET connection_state = 'CONNECTED', connected_generation = current_connection_generation,"
        " provider_account_id = id::text, policy_state = 'ENABLED',"
        " health_state = 'HEALTHY', circuit_state = 'CLOSED' WHERE id = %s",
        [w.mailbox_id],
    )
    _insert(
        su,
        "tenant_rate_policies",
        workspace_id=w.ws,
        mailbox_id=w.mailbox_id,
        kind="MAILBOX",
        unit="MESSAGE",
        window_seconds=86400,
        window_kind="CALENDAR_DAY",
        limit_value=2,
    )
    assignments = ", ".join(f"{column} = %s" for column in RENDERED)
    su.execute(
        f"UPDATE messages SET {assignments}, status = 'SCHEDULED', due_at = %s,"
        " schedule_generation = (SELECT schedule_generation FROM campaigns WHERE id = %s)"
        " WHERE id = %s",
        [*RENDERED.values(), NOON + timedelta(hours=1), w.campaign_id, w.message1_id],
    )
    return w


@pytest.fixture()
def ask(session_factory, world):
    def run(now, *, ws=None):
        session = session_factory()
        try:
            session.execute(text("SET LOCAL ROLE app_api"))
            set_transaction_context(
                session, user_id=world.member, workspace_id=ws or world.ws
            )
            found = campaign_next_send(
                session, ws or world.ws, world.campaign_id, now=now
            )
            return (found.reason, found.at) if found else None
        finally:
            session.close()

    return run


def _sent(su, w, *times) -> None:
    for at in times:
        _insert(
            su,
            "messages",
            id=uuid.uuid4(),
            workspace_id=w.ws,
            purpose="CAMPAIGN",
            campaign_id=w.campaign_id,
            enrollment_id=uuid.uuid4(),
            sequence_id=w.sequence_id,
            step_id=w.step1,
            mailbox_id=w.mailbox_id,
            address_id=w.address_ids[0],
            status="SENT",
            accepted_at=at,
            due_at=at,
            **RENDERED,
        )


def test_planned_due_and_outside_the_window(ask, su, world) -> None:
    def due(at):
        su.execute(
            "UPDATE messages SET due_at = %s WHERE id = %s", [at, world.message1_id]
        )

    assert ask(NOON) == ("PLANNED", NOON + timedelta(hours=1))
    assert ask(NOON + timedelta(hours=2)) == ("DUE_NOW", None)
    first = NEXT_MORNING + timedelta(minutes=7)
    due(first)
    assert ask(EVENING) == ("OUTSIDE_WINDOW", first)
    # A follow-up waiting for days is not explained by tonight's closed window.
    due(first + timedelta(days=2))
    assert ask(EVENING) == ("PLANNED", first + timedelta(days=2))


def test_daily_limit_ends_at_midnight_in_the_workspace_timezone(ask, su, world) -> None:
    now = NOON + timedelta(hours=2)
    # Yesterday's emails do not count, however few hours ago they left.
    _sent(su, world, now - timedelta(hours=23), now - timedelta(hours=22))
    _sent(su, world, now - timedelta(hours=1))
    assert ask(now) == ("DUE_NOW", None)  # 1 of 2 today
    _sent(su, world, now - timedelta(minutes=30))
    assert ask(now) == ("DAILY_LIMIT", NEXT_MORNING)
    # The day is the workspace's: at 14:00 UTC it is already the 5th in Kiritimati
    # (UTC+14) from 10:00 UTC, so midnight comes back at 10:00 UTC tomorrow.
    su.execute(
        'UPDATE workspaces SET defaults = \'{"timezone": "Pacific/Kiritimati"}\''
        " WHERE id = %s",
        [world.ws],
    )
    assert ask(now) == ("DAILY_LIMIT", NEXT_MORNING + timedelta(hours=1))


def test_cooldown_and_a_mailbox_that_cannot_send(ask, su, world) -> None:
    now = NOON + timedelta(hours=2)
    until = now + timedelta(minutes=30)
    su.execute(
        "UPDATE mailboxes SET blocked_until = %s WHERE id = %s",
        [until, world.mailbox_id],
    )
    assert ask(now) == ("MAILBOX_COOLDOWN", until)
    su.execute(
        "UPDATE mailboxes SET pending_safety_count = 1 WHERE id = %s",
        [world.mailbox_id],
    )
    assert ask(now) == ("MAILBOX_UNAVAILABLE", None)


def test_preparing_nothing_waiting_start_and_paused(ask, su, world) -> None:
    def campaign(assignment, *params):
        su.execute(
            f"UPDATE campaigns SET {assignment} WHERE id = %s",
            [*params, world.campaign_id],
        )

    campaign(
        "schedule_generation = schedule_generation + 1"
    )  # resumed, not re-planned yet
    assert ask(NOON) == ("PREPARING", None)
    su.execute("DELETE FROM messages WHERE id = %s", [world.message1_id])
    assert ask(NOON) == ("NOTHING_WAITING", None)
    campaign("status = 'SCHEDULED', start_at = %s", EVENING)
    assert ask(NOON) == ("CAMPAIGN_START", NEXT_MORNING)
    campaign("status = 'PAUSED', start_at = %s, paused_at = %s", NOON, NOON)
    assert ask(NOON) is None


def test_another_workspace_learns_nothing_and_the_page_carries_it(
    ask, su, world, session_factory
) -> None:
    other = seed_world(su)
    assert ask(NOON, ws=other.ws) is None
    session = session_factory()
    try:
        session.execute(text("SET LOCAL ROLE app_api"))
        set_transaction_context(session, user_id=world.member, workspace_id=world.ws)
        context = WorkspaceContext(
            workspace_id=world.ws, user_id=world.member, role_code="MEMBER"
        )
        detail = CampaignService(session).get_campaign(context, world.campaign_id)
        assert detail.next_send is not None
        # The Review tab reads the campaign inside a larger batched read.
        [nested] = read_together(
            session,
            lambda: CampaignService(session).get_campaign(context, world.campaign_id),
        )
        assert nested.next_send == detail.next_send
    finally:
        session.close()
