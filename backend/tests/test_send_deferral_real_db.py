"""`SendingService.execute` on a REAL PostgreSQL: what happens to a claimed message
that cannot be sent yet (mailbox at its limit, no limit configured, mailbox held,
unsubscribe not configured).

The Redis limiter is stood in for (it has its own tests); everything else is real:
the roles (`app_worker_send`), row-level security, the messages constraints and the
state the scheduler would see afterwards. No email is sent and nothing leaves the
machine.
"""

# ruff: noqa: E402, E501 -- imports follow importorskip; long lines are SQL.
from __future__ import annotations

import hashlib
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from unittest.mock import MagicMock, patch

import fakeredis
import pytest

pytest.importorskip("pgserver")
psycopg = pytest.importorskip("psycopg")

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.config import Settings
from app.modules.rate_limit import key_builder
from app.modules.rate_limit.limiter import RedisRateLimiter
from app.modules.rate_limit.schemas import RateDenial, RateLimitDenied, RateScopeKind
from app.modules.scheduler.repository import SchedulerRepository
from app.modules.scheduler.schemas import SendTaskPayload
from app.modules.sending.repository import SendingRepository
from app.modules.sending.service import SendingService
from tests.support.real_pg import throwaway_database
from tests.support.real_seed import World, seed_world

pytestmark = pytest.mark.filterwarnings("ignore")

SUBJECT, BODY = "Quick idea", "<p>Hi</p>"


@pytest.fixture(scope="module")
def uri():
    with throwaway_database() as value:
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


def claimed_message(su, *, with_limit: bool = True) -> World:
    """A campaign email the scheduler has claimed (QUEUED, generation 1), from a
    connected mailbox that, unless told otherwise, has the default daily limit."""
    w = seed_world(su, running=True, members=1)
    now = datetime.now(UTC)
    digest = hashlib.sha256(f"{SUBJECT}\x00{BODY}\x001".encode()).hexdigest()
    su.execute("SET session_replication_role = replica")
    su.execute(
        """UPDATE public.mailboxes SET connection_state='CONNECTED', health_state='HEALTHY',
                  connected_generation=current_connection_generation,
                  provider_account_id='acct-'||id::text WHERE id=%s""",
        [w.mailbox_id],
    )
    su.execute(
        """UPDATE public.messages SET status='QUEUED', dispatch_origin='SCHEDULED', dispatch_generation=1,
                  claim_expires_at=%s, due_at=%s, anchor_at=%s, rendered_at=%s, renderer_version=1,
                  content_subject=%s, content_body_html=%s, content_digest=%s,
                  frozen_destination='lead0@target0.test', frozen_sender_address='sender@acme.test'
           WHERE id=%s""",
        [now + timedelta(minutes=5), now - timedelta(minutes=1), now - timedelta(minutes=1), now,
         SUBJECT, BODY, digest, w.message1_id],
    )
    # Open all day: these tests run at any hour.
    su.execute(
        "UPDATE public.campaign_settings_versions SET window_start_local='00:00', "
        "window_end_local='23:59:59' WHERE id=%s",
        [w.settings_id],
    )
    su.execute("SET session_replication_role = origin")
    if with_limit:
        su.execute(
            """INSERT INTO public.tenant_rate_policies
               (workspace_id, mailbox_id, kind, unit, window_seconds, limit_value, window_kind, min_spacing_seconds)
               VALUES (%s,%s,'MAILBOX','MESSAGE',86400,50,'ROLLING',60)""",
            [w.ws, w.mailbox_id],
        )
    return w


def payload(w: World) -> SendTaskPayload:
    return SendTaskPayload(
        schema_version=1, work_id=str(uuid.uuid4()), delivery_id=str(uuid.uuid4()),
        message_id=str(w.message1_id), dispatch_id=str(uuid.uuid4()),
        resource_id=str(w.message1_id), workspace_id=str(w.ws), dispatch_generation=1,
    )


def run(session_factory, w: World, limiter: MagicMock | None = None, **settings_overrides):
    limiter = limiter or MagicMock()
    limiter.current_generation.return_value = 1
    settings = Settings.current().model_copy(update=settings_overrides)
    with session_factory() as session:
        outcome = SendingService(session, settings=settings, rate_limiter=limiter).execute(payload(w))
    return outcome, limiter


def state(su, w: World):
    return su.execute(
        "SELECT status, dispatch_origin, claim_expires_at IS NULL, due_at, version "
        "FROM public.messages WHERE id=%s",
        [w.message1_id],
    ).fetchone()


def generation(su, w: World) -> int:
    return su.execute(
        "SELECT dispatch_generation FROM public.messages WHERE id=%s", [w.message1_id]
    ).fetchone()[0]


def attempts(su, w: World) -> int:
    return su.execute(
        "SELECT count(*) FROM public.message_attempts WHERE message_id=%s", [w.message1_id]
    ).fetchone()[0]


def minutes_until_due(su, w: World) -> float:
    return (state(su, w)[3] - datetime.now(UTC)).total_seconds() / 60


def denied(retry_after: float) -> RateLimitDenied:
    return RateLimitDenied(
        RateDenial("CAPACITY_DENIED", RateScopeKind.MAILBOX, "mailbox", retry_after)
    )


class TestAMailboxAtItsLimit:
    def test_the_message_goes_back_to_the_scheduler_for_later(self, su, session_factory):
        w = claimed_message(su)
        limiter = MagicMock()
        limiter.reserve.side_effect = denied(7200.0)

        outcome, _ = run(session_factory, w, limiter)

        assert (outcome.outcome, outcome.reason) == ("DEFERRED", "rate_limit_denied")
        status, origin, claim_cleared, _, _ = state(su, w)
        assert (status, origin, claim_cleared) == ("SCHEDULED", None, True)
        assert 119.9 <= minutes_until_due(su, w) <= 121  # the limiter's own two hours
        assert attempts(su, w) == 0  # nothing was authorized, nothing was sent
        assert generation(su, w) == 2  # the claim that was handed back is now stale

    def test_a_short_wait_is_not_shorter_than_thirty_seconds(self, su, session_factory):
        w = claimed_message(su)
        limiter = MagicMock()
        limiter.reserve.side_effect = denied(1.0)

        run(session_factory, w, limiter)

        assert 0.45 <= minutes_until_due(su, w) <= 0.6

    def test_it_is_not_picked_up_again_before_it_is_due(self, su, session_factory):
        w = claimed_message(su)
        limiter = MagicMock()
        limiter.reserve.side_effect = denied(3600.0)
        run(session_factory, w, limiter)

        due_now = su.execute(
            "SELECT count(*) FROM public.messages WHERE id=%s "
            "AND status IN ('SCHEDULED','RETRY_SCHEDULED') AND due_at <= now()",
            [w.message1_id],
        ).fetchone()[0]

        assert due_now == 0

    def test_a_redelivered_task_after_the_hand_back_is_a_harmless_noop(self, su, session_factory):
        w = claimed_message(su)
        limiter = MagicMock()
        limiter.reserve.side_effect = denied(3600.0)
        run(session_factory, w, limiter)
        before = state(su, w)

        outcome, _ = run(session_factory, w, limiter)  # the old queue message arrives again

        # Recognised as stale. At the old generation it would pass the generation
        # check, find the message SCHEDULED and have it permanently skipped.
        assert (outcome.outcome, outcome.reason) == ("NOOP", "stale_dispatch_generation")
        assert state(su, w) == before


def copy_row(su, table: str, source: uuid.UUID, **changed) -> uuid.UUID:
    """A copy of a row under a new id, with some columns changed (triggers must be off)."""
    changed["id"] = uuid.uuid4()
    cols = [
        r[0] for r in su.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_schema='public' "
            "AND table_name=%s AND is_generated='NEVER'",
            [table],
        ).fetchall()
    ]
    values = ", ".join(f"%({c})s" if c in changed else c for c in cols)
    su.execute(
        f"INSERT INTO public.{table} ({', '.join(cols)}) SELECT {values} FROM public.{table} WHERE id=%(source)s",
        {**changed, "source": source},
    )
    return changed["id"]


def add_claimed(su, w: World, count: int, *, status: str = "QUEUED") -> list[uuid.UUID]:
    """More emails of the same campaign and mailbox, claimed (or overdue) like the first."""
    waiting = {} if status == "QUEUED" else {
        "status": status, "dispatch_origin": None, "claim_expires_at": None
    }
    su.execute("SET session_replication_role = replica")
    ids = []
    for _ in range(count):
        email = f"{uuid.uuid4().hex[:8]}@target.test"
        address = copy_row(su, "recipient_addresses", w.address_ids[0], canonical_address=email)
        enrollment = copy_row(
            su, "campaign_enrollments", w.enrollment_id,
            address_id=address, lead_id=uuid.uuid4(), audience_member_id=uuid.uuid4(),
            frozen_destination=email,
        )
        ids.append(copy_row(
            su, "messages", w.message1_id,
            enrollment_id=enrollment, address_id=address, frozen_destination=email, **waiting,
        ))
    su.execute("SET session_replication_role = origin")
    return ids


def full_limiter(w: World, *, sent: int, oldest_minutes_ago: int) -> RedisRateLimiter:
    """The real limiter with `sent` emails in the mailbox's window, a minute apart."""
    client = fakeredis.FakeStrictRedis(decode_responses=True)
    client.set("rl:generation", "1")
    client.set("rl:status", "READY")
    first = datetime.now(UTC) - timedelta(minutes=oldest_minutes_ago)
    times = [(first + timedelta(minutes=i)).timestamp() * 1000 for i in range(sent)]
    key = key_builder.bucket_key(RateScopeKind.MAILBOX, str(w.mailbox_id), "MESSAGE", 86400)
    client.zadd(key, {f"r{i}": at for i, at in enumerate(times)})
    client.set(f"{key}:sp", int(times[-1]))
    return RedisRateLimiter(client=client)


def execute(session_factory, w: World, message_id: uuid.UUID, limiter, generation: int = 1):
    task = payload(w).model_copy(
        update={"message_id": str(message_id), "resource_id": str(message_id),
                "dispatch_generation": generation}
    )
    with session_factory() as session:
        return SendingService(session, settings=Settings.current(), rate_limiter=limiter).execute(task)


def due_times(su, ids) -> list[datetime]:
    return [
        r[0] for r in su.execute(
            "SELECT due_at FROM public.messages WHERE id = ANY(%s) AND status='SCHEDULED' ORDER BY due_at",
            [ids],
        ).fetchall()
    ]


class TestSuccessiveSlots:
    """I-102: refused messages do not all come back at the same moment."""

    def assert_spaced(self, due: list[datetime]) -> None:
        assert all(b - a >= timedelta(seconds=60) for a, b in pairwise(due)), due

    def test_a_backlog_behind_the_cap_gets_one_slot_each_as_sends_expire(self, su, session_factory):
        w = claimed_message(su)
        ids = [w.message1_id, *add_claimed(su, w, 5)]
        limiter = full_limiter(w, sent=50, oldest_minutes_ago=600)

        for mid in ids:
            assert execute(session_factory, w, mid, limiter).reason == "rate_limit_denied"

        due = due_times(su, ids)
        assert len(due) == 6
        self.assert_spaced(due)
        now = datetime.now(UTC)
        assert due[0] >= now + timedelta(hours=14) - timedelta(minutes=1)
        assert due[-1] <= now + timedelta(hours=14, minutes=12)
        generations = su.execute(
            "SELECT DISTINCT dispatch_generation FROM public.messages WHERE id = ANY(%s)", [ids]
        ).fetchall()
        assert generations == [(2,)]

    def test_workers_refusing_at_the_same_moment_take_different_slots(self, su, session_factory):
        w = claimed_message(su)
        ids = [w.message1_id, *add_claimed(su, w, 7)]
        limiter = full_limiter(w, sent=1, oldest_minutes_ago=0)
        # All load their message before any of them reaches the slot lock.
        together = threading.Barrier(4)
        locked = SendingRepository.lock_mailbox_slots

        def lock_together(self, **kwargs):
            together.wait(timeout=20)
            return locked(self, **kwargs)

        with (
            patch.object(SendingRepository, "lock_mailbox_slots", lock_together),
            ThreadPoolExecutor(4) as pool,
        ):
            outcomes = list(pool.map(lambda m: execute(session_factory, w, m, limiter), ids))

        assert {o.reason for o in outcomes} == {"rate_limit_denied"}
        due = due_times(su, ids)
        assert len(due) == 8
        self.assert_spaced(due)

    def test_paused_and_other_tenants_plans_do_not_take_slots(self, su, session_factory):
        w, other = claimed_message(su), claimed_message(su)
        for world, stale in ((w, True), (other, False)):
            [planned] = add_claimed(su, world, 1, status="SCHEDULED")
            su.execute("SET session_replication_role = replica")
            su.execute(
                "UPDATE public.messages SET due_at=now() + interval '60 seconds', "
                "schedule_generation = schedule_generation + %s WHERE id=%s",
                [1 if stale else 0, planned],
            )
        su.execute("SET session_replication_role = origin")

        execute(session_factory, w, w.message1_id, full_limiter(w, sent=1, oldest_minutes_ago=0))

        assert 1 <= minutes_until_due(su, w) <= 1.5  # just after the last send plus the spacing

    def test_a_slot_outside_the_sending_window_moves_into_it(self, su, session_factory):
        w = claimed_message(su)
        tomorrow = (datetime.now(UTC) + timedelta(days=1)).date()
        su.execute("SET session_replication_role = replica")
        su.execute(
            "UPDATE public.campaign_settings_versions SET weekday_set=%s, window_start_local='09:00', "
            "window_end_local='17:00' WHERE id=%s",
            [1 << tomorrow.weekday(), w.settings_id],
        )
        su.execute("SET session_replication_role = origin")

        execute(session_factory, w, w.message1_id, full_limiter(w, sent=1, oldest_minutes_ago=0))

        due = state(su, w)[3].astimezone(UTC)
        assert (due.date(), due.hour, due.minute) == (tomorrow, 9, 0)

    def test_a_released_mailbox_resumes_without_a_burst(self, su, session_factory):
        w = claimed_message(su)
        ids = add_claimed(su, w, 4, status="SCHEDULED")
        hold = uuid.uuid4()
        su.execute(
            """INSERT INTO public.safety_holds
               (id, workspace_id, source_work_identity, target_kind, target_mailbox_id, status, reason)
               VALUES (%s,%s,'auto-bounce:burst','MAILBOX',%s,'ACTIVE','Bounce rate 30%%')""",
            [hold, w.ws, w.mailbox_id],
        )

        def claimable() -> set[uuid.UUID]:
            with session_factory() as session:
                found = SchedulerRepository(session).find_due_messages(limit=500)
                return {m.id for m in found} & set(ids)

        assert claimable() == set()  # held: nothing is even claimed
        su.execute("UPDATE public.safety_holds SET status='RESOLVED', resolved_at=now() WHERE id=%s", [hold])
        assert claimable() == set(ids)

        # One email has just gone; everything else claimed with it waits its turn.
        limiter = full_limiter(w, sent=1, oldest_minutes_ago=0)
        su.execute("SET session_replication_role = replica")
        su.execute(
            "UPDATE public.messages SET status='QUEUED', dispatch_origin='SCHEDULED', "
            "claim_expires_at=now() + interval '5 minutes' WHERE id = ANY(%s)",
            [ids],
        )
        su.execute("SET session_replication_role = origin")
        for mid in ids:
            assert execute(session_factory, w, mid, limiter).reason == "rate_limit_denied"
        due = due_times(su, ids)
        assert len(due) == 4
        self.assert_spaced(due)


class TestAMailboxWithNoLimit:
    def test_it_never_sends_unlimited(self, su, session_factory):
        w = claimed_message(su, with_limit=False)

        outcome, limiter = run(session_factory, w)

        assert (outcome.outcome, outcome.reason) == ("DEFERRED", "mailbox_limits_missing")
        limiter.reserve.assert_not_called()  # no capacity was even asked for
        assert state(su, w)[0] == "SCHEDULED" and attempts(su, w) == 0
        assert 14 <= minutes_until_due(su, w) <= 17

    def test_it_sends_as_soon_as_a_limit_exists(self, su, session_factory):
        w = claimed_message(su, with_limit=False)
        run(session_factory, w)
        su.execute(
            """INSERT INTO public.tenant_rate_policies
               (workspace_id, mailbox_id, kind, unit, window_seconds, limit_value, window_kind, min_spacing_seconds)
               VALUES (%s,%s,'MAILBOX','MESSAGE',86400,50,'ROLLING',60)""",
            [w.ws, w.mailbox_id],
        )
        # The scheduler would claim it again once due; make it due and claim it.
        su.execute(
            "UPDATE public.messages SET due_at = now() - interval '1 minute' WHERE id=%s",
            [w.message1_id],
        )
        su.execute(
            "UPDATE public.messages SET status='QUEUED', dispatch_origin='SCHEDULED', dispatch_generation=3, "
            "claim_expires_at = now() + interval '5 minutes' WHERE id=%s",
            [w.message1_id],
        )
        limiter = MagicMock()
        limiter.reserve.side_effect = denied(60.0)  # reaches the limiter now

        with session_factory() as session:
            limiter.current_generation.return_value = 1
            service = SendingService(session, settings=Settings.current(), rate_limiter=limiter)
            outcome = service.execute(payload(w).model_copy(update={"dispatch_generation": 3}))

        assert outcome.reason == "rate_limit_denied"
        limiter.reserve.assert_called_once()


class TestAHeldMailbox:
    def test_its_messages_wait_fifteen_minutes_instead_of_churning(self, su, session_factory):
        w = claimed_message(su)
        su.execute(
            """INSERT INTO public.safety_holds
               (workspace_id, source_work_identity, target_kind, target_mailbox_id, status, reason)
               VALUES (%s,'auto-bounce:test','MAILBOX',%s,'ACTIVE','Bounce rate 12%%')""",
            [w.ws, w.mailbox_id],
        )

        outcome, limiter = run(session_factory, w)

        assert (outcome.outcome, outcome.reason) == ("DEFERRED", "safety_hold_active")
        limiter.reserve.assert_not_called()
        assert state(su, w)[0] == "SCHEDULED" and attempts(su, w) == 0
        assert 14 <= minutes_until_due(su, w) <= 17

    def test_a_release_lets_the_next_claim_through_to_the_limiter(self, su, session_factory):
        w = claimed_message(su)
        su.execute(
            """INSERT INTO public.safety_holds
               (id, workspace_id, source_work_identity, target_kind, target_mailbox_id, status, reason)
               VALUES (%s,%s,'auto-bounce:test','MAILBOX',%s,'ACTIVE','Bounce rate 12%%')""",
            [uuid.uuid4(), w.ws, w.mailbox_id],
        )
        run(session_factory, w)
        su.execute(
            "UPDATE public.safety_holds SET status='RESOLVED', resolved_at=now() WHERE workspace_id=%s",
            [w.ws],
        )
        su.execute(
            "UPDATE public.messages SET status='QUEUED', dispatch_origin='SCHEDULED', dispatch_generation=3, "
            "claim_expires_at = now() + interval '5 minutes' WHERE id=%s",
            [w.message1_id],
        )
        limiter = MagicMock()
        limiter.reserve.side_effect = denied(60.0)
        limiter.current_generation.return_value = 1

        with session_factory() as session:
            outcome = SendingService(session, settings=Settings.current(), rate_limiter=limiter).execute(
                payload(w).model_copy(update={"dispatch_generation": 3})
            )

        assert outcome.reason == "rate_limit_denied"  # past the hold gate, stopped only by the limiter


class TestUnsubscribeNotConfigured:
    def test_nothing_is_sent_and_the_message_waits(self, su, session_factory):
        w = claimed_message(su)

        outcome, limiter = run(session_factory, w, unsubscribe_signing_key="")

        assert (outcome.outcome, outcome.reason) == ("DEFERRED", "unsubscribe_not_configured")
        limiter.reserve.assert_not_called()
        assert state(su, w)[0] == "SCHEDULED" and attempts(su, w) == 0
        assert 14 <= minutes_until_due(su, w) <= 17


class TestAnotherTenant:
    def test_deferring_one_tenants_message_leaves_anothers_alone(self, su, session_factory):
        mine = claimed_message(su)
        theirs = claimed_message(su)
        limiter = MagicMock()
        limiter.reserve.side_effect = denied(3600.0)

        run(session_factory, mine, limiter)

        assert state(su, mine)[0] == "SCHEDULED"
        assert state(su, theirs)[0] == "QUEUED"
