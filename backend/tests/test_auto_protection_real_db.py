"""Automatic mailbox protection on a REAL PostgreSQL, as the real roles.

The evaluator reads as `app_worker_general` and writes as `app_worker_sync`; people
list and release holds as `app_api`. Row-level security, column grants and the
safety-counter trigger are all enforced. Nothing here touches a shared database.
"""

# ruff: noqa: E402, E501 -- imports follow importorskip; long lines are SQL.
from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

pytest.importorskip("pgserver")
psycopg = pytest.importorskip("psycopg")

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import sessionmaker

from app.api.deps import WorkspaceContext, get_db, get_workspace_context
from app.core.crypto import encrypt_credentials
from app.main import app
from app.modules.notifications.service import NotificationService
from app.modules.safety.evaluator import MailboxSafetyEvaluator
from tests.support.real_pg import throwaway_database
from tests.support.real_seed import World, _insert, seed_world

pytestmark = pytest.mark.filterwarnings("ignore")

NOW = datetime(2026, 3, 10, 12, 0, tzinfo=UTC)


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


def scalar(su, sql: str, params: list | None = None):
    return su.execute(sql, params or []).fetchone()[0]


def add_sent(su, w: World, *, sent: int, bounced: int, age: timedelta = timedelta(hours=1),
             mailbox_id: uuid.UUID | None = None, bounce_type: str = "HARD",
             code: str | None = None, detail: str | None = None) -> None:
    """`sent` emails accepted `age` ago from the mailbox, `bounced` of them with a BOUNCED event."""
    mailbox = mailbox_id or w.mailbox_id
    accepted = NOW - age
    su.execute("SET session_replication_role = replica")
    for i in range(sent):
        message, enrollment = uuid.uuid4(), uuid.uuid4()
        _insert(su, "campaign_enrollments", id=enrollment, workspace_id=w.ws, campaign_id=w.campaign_id, audience_id=w.audience_id,
                audience_member_id=uuid.uuid4(), sequence_id=w.sequence_id, lead_id=uuid.uuid4(), address_id=uuid.uuid4(),
                frozen_destination="lead@target.test", state="ACTIVE", next_step_id=w.step2, next_sequence_position=3,
                assigned_mailbox_id=mailbox, frozen_variables={})
        su.execute(
            """INSERT INTO public.messages
               (id, workspace_id, purpose, campaign_id, enrollment_id, sequence_id, step_id,
                mailbox_id, address_id, status, due_at, anchor_at, accepted_at, rendered_at,
                content_subject, content_body_html, content_digest, frozen_destination,
                frozen_sender_address)
               VALUES (%s,%s,'CAMPAIGN',%s,%s,%s,%s,%s,%s,'SENT',%s,%s,%s,%s,
                       'Hello','<p>Hi</p>',%s,'lead@target.test','sender@acme.test')""",
            [message, w.ws, w.campaign_id, enrollment, w.sequence_id, w.step1, mailbox,
             w.address_ids[0], accepted, accepted, accepted, accepted, "a" * 64],
        )
        if i < bounced:
            su.execute(
                """INSERT INTO public.message_events
                   (workspace_id, message_id, kind, bounce_type, bounce_code, detail, source,
                    first_occurred_at, last_occurred_at)
                   VALUES (%s,%s,'BOUNCED',%s,%s,%s,'test',%s,%s)""",
                [w.ws, message, bounce_type, code, detail, accepted, accepted],
            )
    su.execute("SET session_replication_role = origin")


def new_mailbox(su, w: World) -> uuid.UUID:
    mailbox_id = uuid.uuid4()
    su.execute(
        "INSERT INTO public.mailboxes (id, workspace_id, provider, original_address) VALUES (%s,%s,'SMTP',%s)",
        [mailbox_id, w.ws, f"other-{mailbox_id.hex[:6]}@acme.test"],
    )
    return mailbox_id


def evaluate(session_factory, w: World, mailbox_id=None, now: datetime = NOW):
    with session_factory() as session:
        result = MailboxSafetyEvaluator(session).evaluate(
            workspace_id=w.ws, mailbox_id=mailbox_id or w.mailbox_id, now=now
        )
        session.commit()
    return result


def holds(su, w: World, mailbox_id=None, status: str | None = None):
    sql = "SELECT source_work_identity, status, reason FROM public.safety_holds WHERE workspace_id=%s AND target_mailbox_id=%s"
    params: list = [w.ws, mailbox_id or w.mailbox_id]
    if status:
        sql += " AND status=%s"
        params.append(status)
    return su.execute(sql + " ORDER BY created_at", params).fetchall()


def pending(su, w: World, mailbox_id=None) -> int:
    return scalar(
        su, "SELECT pending_safety_count FROM public.mailboxes WHERE workspace_id=%s AND id=%s",
        [w.ws, mailbox_id or w.mailbox_id],
    )


class TestEvaluator:
    def test_a_critical_bounce_rate_holds_the_mailbox(self, su, session_factory):
        w = seed_world(su, running=False, members=1)
        add_sent(su, w, sent=40, bounced=4)  # 10%

        result = evaluate(session_factory, w)

        assert (result.sent, result.bounced, result.level, result.held) == (40, 4, "CRITICAL", True)
        [(identity, status, reason)] = holds(su, w)
        assert identity == f"auto-bounce:{w.mailbox_id}:2026-03-10"
        assert status == "ACTIVE" and "10.0%" in reason and "4 of 40" in reason
        assert pending(su, w) == 1  # the send gate reads this counter

    def test_a_held_mailbox_is_reported_to_the_send_gate(self, su, session_factory):
        w = seed_world(su, running=False, members=1)
        add_sent(su, w, sent=40, bounced=4)

        evaluate(session_factory, w)

        # gates.check_safety_holds refuses to send when this is above zero.
        assert pending(su, w) > 0

    @pytest.mark.parametrize(
        ("sent", "bounced", "why"),
        [
            (39, 39, "too few sends for the rate to mean anything"),
            (100, 5, "exactly 5% is not above the threshold"),
            (100, 3, "a warning level, not critical"),
            (100, 0, "no bounces"),
        ],
    )
    def test_it_leaves_a_mailbox_alone_below_the_threshold(self, su, session_factory, sent, bounced, why):
        w = seed_world(su, running=False, members=1)
        add_sent(su, w, sent=sent, bounced=bounced)

        result = evaluate(session_factory, w)

        assert result.held is False, why
        assert holds(su, w) == [] and pending(su, w) == 0

    def test_just_above_five_percent_is_held(self, su, session_factory):
        w = seed_world(su, running=False, members=1)
        add_sent(su, w, sent=100, bounced=6)

        assert evaluate(session_factory, w).held is True

    def test_sends_older_than_seven_days_do_not_count(self, su, session_factory):
        w = seed_world(su, running=False, members=1)
        add_sent(su, w, sent=30, bounced=30, age=timedelta(days=8))  # a bad old list
        add_sent(su, w, sent=100, bounced=0)

        result = evaluate(session_factory, w)

        assert (result.sent, result.bounced, result.held) == (100, 0, False)

    def test_repeating_it_places_one_hold(self, su, session_factory):
        w = seed_world(su, running=False, members=1)
        add_sent(su, w, sent=40, bounced=4)

        first = evaluate(session_factory, w)
        second = evaluate(session_factory, w, now=NOW + timedelta(minutes=5))

        assert (first.held, second.held) == (True, False)
        assert len(holds(su, w)) == 1 and pending(su, w) == 1

    def test_an_unreleased_hold_from_yesterday_is_not_doubled_today(self, su, session_factory):
        w = seed_world(su, running=False, members=1)
        add_sent(su, w, sent=40, bounced=4)
        evaluate(session_factory, w)

        again = evaluate(session_factory, w, now=NOW + timedelta(days=1))

        assert again.held is False
        assert len(holds(su, w)) == 1 and pending(su, w) == 1

    def test_only_the_affected_mailbox_is_held(self, su, session_factory):
        w = seed_world(su, running=False, members=1)
        healthy = new_mailbox(su, w)
        add_sent(su, w, sent=40, bounced=4)
        add_sent(su, w, sent=60, bounced=0, mailbox_id=healthy)

        evaluate(session_factory, w)
        evaluate(session_factory, w, mailbox_id=healthy)

        assert len(holds(su, w)) == 1
        assert holds(su, w, healthy) == [] and pending(su, w, healthy) == 0

    def test_another_workspaces_sends_are_not_counted(self, su, session_factory):
        mine = seed_world(su, running=False, members=1)
        theirs = seed_world(su, running=False, members=1)
        add_sent(su, theirs, sent=40, bounced=40)
        add_sent(su, mine, sent=40, bounced=0)

        result = evaluate(session_factory, mine)

        assert (result.sent, result.bounced, result.held) == (40, 0, False)
        assert holds(su, theirs) == []

    def test_a_mailbox_with_no_sends_is_fine(self, su, session_factory):
        w = seed_world(su, running=False, members=1)

        result = evaluate(session_factory, w)

        assert (result.sent, result.bounced, result.level, result.held) == (0, 0, None, False)


class TestFairCounting:
    """I-102: bounces that say nothing about the list do not hold a mailbox."""

    @pytest.mark.parametrize(
        ("bounce_type", "code", "detail"),
        [
            ("HARD", "5.4.14", "Hop count exceeded - possible mail loop"),
            ("HARD", "5.7.133", "SenderNotAuthenticatedForGroup"),
            ("HARD", "5.7.193", None),
            ("SOFT", "4.2.2", "mailbox full"),
        ],
    )
    def test_recipient_side_bounces_are_left_out(self, su, session_factory, bounce_type, code, detail):
        w = seed_world(su, running=False, members=1)
        add_sent(su, w, sent=40, bounced=20, bounce_type=bounce_type, code=code, detail=detail)
        add_sent(su, w, sent=60, bounced=2, code="5.1.1", detail="user unknown")

        result = evaluate(session_factory, w)

        assert (result.sent, result.bounced, result.held) == (100, 2, False)
        assert holds(su, w) == []

    @pytest.mark.parametrize(
        ("code", "detail"),
        [("5.1.1", "user unknown"), ("5.4.4", None), ("5.7.1", "blocked by policy"), (None, None)],
    )
    def test_bad_addresses_and_rejections_still_count(self, su, session_factory, code, detail):
        w = seed_world(su, running=False, members=1)
        add_sent(su, w, sent=40, bounced=4, code=code, detail=detail)

        assert evaluate(session_factory, w).held is True

    def test_an_active_hold_stays_even_if_its_bounces_no_longer_count(self, su, session_factory):
        w = seed_world(su, running=False, members=1)
        add_sent(su, w, sent=40, bounced=4)
        evaluate(session_factory, w)
        su.execute(
            "UPDATE public.message_events SET bounce_code='5.4.14' WHERE workspace_id=%s", [w.ws]
        )

        assert evaluate(session_factory, w).bounced == 0
        assert len(holds(su, w, status="ACTIVE")) == 1 and pending(su, w) == 1


def hold_notifications(su, w: World):
    return su.execute(
        "SELECT recipient_user_id, summary, resource_link FROM public.notifications "
        "WHERE workspace_id=%s AND type='mailbox.bounce_hold'",
        [w.ws],
    ).fetchall()


class TestNotification:
    def test_each_manager_is_told_once_per_hold(self, su, session_factory, caplog):
        w = seed_world(su, running=False, members=1)
        add_sent(su, w, sent=40, bounced=12)

        with caplog.at_level(logging.WARNING, logger="app.modules.safety.evaluator"):
            evaluate(session_factory, w)
            evaluate(session_factory, w, now=NOW + timedelta(minutes=5))
            evaluate(session_factory, w, now=NOW + timedelta(days=1))

        rows = hold_notifications(su, w)
        assert {r[0] for r in rows} == {w.owner, w.manager} and len(rows) == 2  # not the MEMBER
        assert "sender@acme.test is paused: 30.0%" in rows[0][1] and "(12 of 40)" in rows[0][1]
        assert rows[0][2] == f"/app/mailboxes/{w.mailbox_id}"
        [line] = [r.getMessage() for r in caplog.records]
        assert line.startswith("MAILBOX_AUTO_HELD") and str(w.mailbox_id) in line and "@" not in line

    def test_a_new_hold_after_a_release_is_announced_again(self, su, session_factory):
        w = seed_world(su, running=False, members=1)
        add_sent(su, w, sent=40, bounced=12)
        evaluate(session_factory, w)
        su.execute(
            "UPDATE public.safety_holds SET status='RESOLVED', resolved_at=now() WHERE workspace_id=%s",
            [w.ws],
        )
        evaluate(session_factory, w, now=NOW + timedelta(days=1))

        assert len(hold_notifications(su, w)) == 4

    def test_a_failed_notification_does_not_undo_the_hold(self, su, session_factory, caplog):
        w = seed_world(su, running=False, members=1)
        add_sent(su, w, sent=40, bounced=12)

        with patch.object(NotificationService, "create_notification", side_effect=RuntimeError("boom")):
            assert evaluate(session_factory, w).held is True

        assert pending(su, w) == 1 and hold_notifications(su, w) == []
        assert "MAILBOX_HOLD_NOTIFICATION_FAILED" in caplog.text


class TestReleaseAndEvaluateTogether:
    def test_a_release_holds_for_the_rest_of_the_day_and_returns_the_next(self, su, session_factory):
        """A person who releases a hold is not overridden five minutes later; if the
        rate is still critical the next day, the mailbox is held again."""
        w = seed_world(su, running=False, members=1)
        add_sent(su, w, sent=40, bounced=4)
        evaluate(session_factory, w)
        su.execute(
            "UPDATE public.safety_holds SET status='RESOLVED', resolved_at=now() WHERE workspace_id=%s",
            [w.ws],
        )
        assert pending(su, w) == 0

        same_day = evaluate(session_factory, w, now=NOW + timedelta(hours=3))
        next_day = evaluate(session_factory, w, now=NOW + timedelta(days=1))

        assert same_day.held is False
        assert next_day.held is True
        assert len(holds(su, w)) == 2 and len(holds(su, w, status="ACTIVE")) == 1
        assert pending(su, w) == 1


class TestReleaseLastsUntilTheEndOfTheDay:
    """A release counts from the day it is made, whatever day the hold is from.
    Production, 2026-12-24: holds of 22 December were released and back in minutes."""

    def held_since_yesterday(self, su, session_factory) -> tuple[World, uuid.UUID, datetime]:
        w = seed_world(su, running=False, members=1)
        now = datetime.now(UTC)
        add_sent(su, w, sent=40, bounced=12, age=NOW - now + timedelta(hours=1))
        yesterday = now - timedelta(days=1)
        su.execute(
            """INSERT INTO public.safety_holds
               (workspace_id, source_work_identity, target_kind, target_mailbox_id, status, reason, created_at)
               VALUES (%s,%s,'MAILBOX',%s,'ACTIVE','Bounce rate 30.0%% over the last 7 days (12 of 40 emails).',%s)""",
            [w.ws, f"auto-bounce:{w.mailbox_id}:{yesterday:%Y-%m-%d}", w.mailbox_id, yesterday],
        )
        hold_id = scalar(su, "SELECT id FROM public.safety_holds WHERE workspace_id=%s", [w.ws])
        return w, hold_id, now

    def test_a_hold_from_yesterday_released_today(self, su, session_factory, client_as):
        w, hold_id, now = self.held_since_yesterday(su, session_factory)
        released = client_as(w, w.manager, "MANAGER").post(f"{holds_url(w)}/{hold_id}/release")
        assert released.status_code == 200, released.text

        end_of_day = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
        for at in (now, end_of_day - timedelta(seconds=1)):
            assert evaluate(session_factory, w, now=at).held is False
        assert pending(su, w) == 0 and len(holds(su, w)) == 1

        assert evaluate(session_factory, w, now=end_of_day).held is True
        assert pending(su, w) == 1

        [state] = su.execute(
            "SELECT after_state FROM public.audit_events WHERE workspace_id=%s "
            "AND action='mailbox.safety_hold_released'",
            [w.ws],
        ).fetchone()
        assert datetime.fromisoformat(state["no_auto_hold_until"]) == end_of_day

    def test_it_only_covers_the_released_mailbox_and_bounce_holds(self, su, session_factory):
        w = seed_world(su, running=False, members=1)
        other = new_mailbox(su, w)
        for mailbox in (w.mailbox_id, other):
            add_sent(su, w, sent=40, bounced=12, mailbox_id=mailbox)
        # Released today: another mailbox's bounce hold, and this one's sync hold.
        for identity, mailbox in ((f"auto-bounce:{other}:2026-01-01", other), ("resync:x", w.mailbox_id)):
            su.execute(
                """INSERT INTO public.safety_holds
                   (workspace_id, source_work_identity, target_kind, target_mailbox_id, status, reason, resolved_at)
                   VALUES (%s,%s,'MAILBOX',%s,'RESOLVED','x',%s)""",
                [w.ws, identity, mailbox, NOW],
            )

        assert evaluate(session_factory, w).held is True
        assert evaluate(session_factory, w, other).held is False


@pytest.fixture()
def client_as(session_factory):
    def make(w: World, user: uuid.UUID, role: str) -> TestClient:
        def override_db():
            with session_factory() as session:
                session.execute(text("SET LOCAL ROLE app_api"))
                session.execute(
                    text("SELECT set_config('app.user_id', :u, true), set_config('app.workspace_id', :w, true)"),
                    {"u": str(user), "w": str(w.ws)},
                )
                yield session
                session.commit()

        app.dependency_overrides[get_db] = override_db
        app.dependency_overrides[get_workspace_context] = lambda: WorkspaceContext(
            workspace_id=w.ws, user_id=user, role_code=role
        )
        return TestClient(app)

    yield make
    app.dependency_overrides.clear()


def connect_mailbox(su, w: World) -> None:
    """A live SMTP connection: reading it switches the transaction to app_connection."""
    su.execute("SET session_replication_role = replica")
    ciphertext, key_id, nonce = encrypt_credentials({"password": "x"}, w.ws, w.mailbox_id, "SMTP")
    su.execute(
        """INSERT INTO public.mailbox_connections
           (workspace_id, mailbox_id, generation, auth_mechanism, credential_ciphertext,
            encryption_key_id, nonce, protected_config)
           VALUES (%s,%s,1,'SMTP_PASSWORD',%s,%s,%s,%s)""",
        [w.ws, w.mailbox_id, ciphertext, key_id, nonce,
         '{"host": "smtp.acme.test", "port": 587, "security_mode": "STARTTLS", "username": "sender"}'],
    )
    su.execute(
        "UPDATE public.mailboxes SET connection_state='CONNECTED', provider_account_id=id::text, connected_generation=1, "
        "current_connection_generation=1 WHERE id=%s",
        [w.mailbox_id],
    )
    su.execute("SET session_replication_role = origin")


def held_world(su, session_factory) -> tuple[World, uuid.UUID]:
    w = seed_world(su, running=False, members=1)
    connect_mailbox(su, w)
    add_sent(su, w, sent=40, bounced=4)
    evaluate(session_factory, w)
    hold_id = scalar(su, "SELECT id FROM public.safety_holds WHERE workspace_id=%s", [w.ws])
    return w, hold_id


def holds_url(w: World, mailbox_id=None) -> str:
    return f"/api/v1/workspaces/{w.ws}/mailboxes/{mailbox_id or w.mailbox_id}/safety-holds"


def launched_world(su, session_factory) -> World:
    """A RUNNING campaign whose sender is held, with three emails still to go."""
    w = seed_world(su, running=True, members=1)
    add_sent(su, w, sent=43, bounced=8, code="5.1.1", detail="x@y.test: user unknown")
    su.execute("SET session_replication_role = replica")
    su.execute(
        "INSERT INTO public.campaign_mailboxes (workspace_id, campaign_id, mailbox_id) VALUES (%s,%s,%s) "
        "ON CONFLICT DO NOTHING",
        [w.ws, w.campaign_id, w.mailbox_id],
    )
    su.execute(
        """UPDATE public.messages SET status='SCHEDULED', accepted_at=NULL, due_at=now() - interval '1 day'
           WHERE id IN (SELECT id FROM public.messages WHERE workspace_id=%s AND status='SENT'
                        AND id NOT IN (SELECT message_id FROM public.message_events WHERE workspace_id=%s)
                        LIMIT 3)""",
        [w.ws, w.ws],
    )
    su.execute("SET session_replication_role = origin")
    evaluate(session_factory, w)
    return w


class TestVisibility:
    def test_the_mailbox_list_and_page_carry_the_hold(self, su, session_factory, client_as):
        w, hold_id = held_world(su, session_factory)
        healthy = new_mailbox(su, w)
        client = client_as(w, w.member, "MEMBER")
        base = f"/api/v1/workspaces/{w.ws}/mailboxes"

        listed = {m["id"]: m["bounce_hold"] for m in client.get(base).json()}

        hold = listed[str(w.mailbox_id)]
        assert (hold["bounce_rate"], hold["bounced"], hold["sent"]) == (10.0, 4, 40)
        assert hold["held_at"]
        assert listed[str(healthy)] is None
        assert client.get(f"{base}/{w.mailbox_id}").json()["bounce_hold"] == hold

        client_as(w, w.manager, "MANAGER").post(f"{holds_url(w)}/{hold_id}/release")
        assert client.get(f"{base}/{w.mailbox_id}").json()["bounce_hold"] is None

    def test_the_hold_lists_its_top_bounce_reasons(self, su, session_factory, client_as):
        w = seed_world(su, running=False, members=1)
        now = datetime.now(UTC)
        age = NOW - now + timedelta(hours=1)  # an hour before the hold row, which is stamped now()
        add_sent(su, w, sent=40, bounced=9, age=age, code="5.1.1", detail="a@b.test unknown")
        add_sent(su, w, sent=5, bounced=2, age=age, code="5.4.14", detail="Hop count exceeded")
        evaluate(session_factory, w, now=now)

        response = client_as(w, w.member, "MEMBER").get(holds_url(w))

        [hold] = response.json()
        assert (hold["bounce_rate"], hold["bounced"], hold["sent"]) == (20.0, 9, 45)
        assert hold["top_reasons"] == [
            {"label": "Address or domain doesn't exist", "count": 9},
            {"label": "Mail loop on the recipient's side", "count": 2},
        ]
        assert "a@b.test" not in response.text

    def test_the_campaign_list_and_page_say_what_is_waiting(self, su, session_factory, client_as):
        w = launched_world(su, session_factory)
        client = client_as(w, w.member, "MEMBER")
        base = f"/api/v1/workspaces/{w.ws}/campaigns"

        [item] = client.get(base).json()["items"]
        page = client.get(f"{base}/{w.campaign_id}").json()

        assert item["bounce_hold"] == {
            "mailboxes": [{"id": str(w.mailbox_id), "email_address": "sender@acme.test"}],
            "waiting": 3,
        }
        assert item["bounce_stats"] == {
            "contacted": 40, "bounced": 8, "bounce_rate": 20.0,
            "top_reasons": [{"label": "Address or domain doesn't exist", "count": 8}],
        }
        assert (page["bounce_hold"], page["bounce_stats"]) == (item["bounce_hold"], item["bounce_stats"])

    def test_soft_bounces_are_not_in_the_campaign_rate(self, su, session_factory, client_as):
        w = seed_world(su, running=True, members=1)
        add_sent(su, w, sent=10, bounced=5, bounce_type="SOFT")

        page = client_as(w, w.member, "MEMBER").get(
            f"/api/v1/workspaces/{w.ws}/campaigns/{w.campaign_id}"
        ).json()

        assert page["bounce_stats"] == {"contacted": 10, "bounced": 0, "bounce_rate": 0.0, "top_reasons": []}
        assert page["bounce_hold"] is None

    def test_another_workspace_sees_none_of_it(self, su, session_factory, client_as):
        mine = launched_world(su, session_factory)
        theirs = seed_world(su, running=True, members=1)
        client = client_as(theirs, theirs.manager, "MANAGER")
        base = f"/api/v1/workspaces/{theirs.ws}"

        [item] = client.get(f"{base}/campaigns").json()["items"]
        assert item["bounce_hold"] is None and item["bounce_stats"] is None
        assert [m["bounce_hold"] for m in client.get(f"{base}/mailboxes").json()] == [None]
        assert client.get(f"{base}/campaigns/{mine.campaign_id}").status_code == 404


class TestSafetyHoldRoles:
    """I-104: each read runs as a role production lets read safety_holds."""

    def test_the_test_database_grants_what_production_does(self, su):
        # Production, read-only check 2026-12-24. A wider grant here would hide a read
        # under the wrong role.
        readers = {"app_api", "app_erasure", "app_worker_general", "app_worker_sync"}
        granted = su.execute(
            "SELECT rolname FROM pg_roles WHERE rolname LIKE 'app\\_%' "
            "AND has_any_column_privilege(oid, 'public.safety_holds', 'SELECT')"
        ).fetchall()
        policies = su.execute(
            "SELECT DISTINCT unnest(roles)::text FROM pg_policies "
            "WHERE schemaname='public' AND tablename='safety_holds'"
        ).fetchall()

        assert {r[0] for r in granted} == readers
        assert {r[0] for r in policies} == readers

    def test_every_read_runs_as_a_role_that_may(self, su, session_factory, client_as):
        roles: list[str] = []

        def record(conn, cursor, statement, parameters, context, executemany):
            if "public.safety_holds" in statement:
                cursor.execute("SELECT current_user")
                roles.append(cursor.fetchone()[0])

        engine = session_factory.kw["bind"]
        event.listen(engine, "before_cursor_execute", record)
        try:
            w = launched_world(su, session_factory)  # evaluator: check, hold, notify
            assert set(roles) == {"app_worker_sync"}
            assert len(hold_notifications(su, w)) == 2
            roles.clear()
            connect_mailbox(su, w)
            client = client_as(w, w.manager, "MANAGER")
            base = f"/api/v1/workspaces/{w.ws}"
            for path in (
                "mailboxes", f"mailboxes/{w.mailbox_id}", f"mailboxes/{w.mailbox_id}/safety-holds",
                "campaigns", f"campaigns/{w.campaign_id}",
            ):
                assert client.get(f"{base}/{path}").status_code == 200, path
        finally:
            event.remove(engine, "before_cursor_execute", record)

        assert roles == ["app_api"] * 5

    def test_a_held_mailbox_can_still_be_edited(self, su, session_factory, client_as):
        w, _ = held_world(su, session_factory)
        client = client_as(w, w.manager, "MANAGER")
        url = f"/api/v1/workspaces/{w.ws}/mailboxes/{w.mailbox_id}"

        renamed = client.patch(url, json={"sender_display_name": "Ada", "signature_html": None})
        with patch("app.modules.mailboxes.providers.smtp.SmtpProvider.validate_connection"):
            moved = client.patch(f"{url}/smtp", json={"host": "smtp2.acme.test"})

        assert (renamed.status_code, moved.status_code) == (200, 200)
        assert moved.json()["smtp_config"]["host"] == "smtp2.acme.test"
        assert moved.json()["bounce_hold"]["bounced"] == 4


class TestHoldEndpoints:
    def test_a_member_can_see_why_the_mailbox_is_held(self, su, session_factory, client_as):
        w, hold_id = held_world(su, session_factory)

        response = client_as(w, w.member, "MEMBER").get(holds_url(w))

        assert response.status_code == 200, response.text
        [hold] = response.json()
        assert hold["id"] == str(hold_id)
        assert hold["kind"] == "HIGH_BOUNCE_RATE" and hold["status"] == "ACTIVE"
        assert "10.0%" in hold["reason"]

    def test_a_manager_releases_the_hold_and_it_is_audited(self, su, session_factory, client_as):
        w, hold_id = held_world(su, session_factory)

        response = client_as(w, w.manager, "MANAGER").post(f"{holds_url(w)}/{hold_id}/release")

        assert response.status_code == 200, response.text
        assert response.json()["status"] == "RESOLVED" and response.json()["resolved_at"]
        assert pending(su, w) == 0  # the mailbox can send again
        assert holds(su, w, status="ACTIVE") == []
        audit = su.execute(
            "SELECT actor_kind, actor_id, action, target_type, target_id, after_state "
            "FROM public.audit_events WHERE workspace_id=%s AND action='mailbox.safety_hold_released'",
            [w.ws],
        ).fetchall()
        assert len(audit) == 1
        kind, actor, _, target_type, target, state = audit[0]
        assert (kind, actor, target_type, target) == ("USER", w.manager, "mailbox", w.mailbox_id)
        assert state["hold_id"] == str(hold_id) and state["kind"] == "HIGH_BOUNCE_RATE"

    def test_the_listing_is_empty_after_the_release(self, su, session_factory, client_as):
        w, hold_id = held_world(su, session_factory)
        client = client_as(w, w.manager, "MANAGER")
        client.post(f"{holds_url(w)}/{hold_id}/release")

        assert client.get(holds_url(w)).json() == []

    def test_releasing_twice_is_harmless_and_audited_once(self, su, session_factory, client_as):
        w, hold_id = held_world(su, session_factory)
        client = client_as(w, w.manager, "MANAGER")

        first = client.post(f"{holds_url(w)}/{hold_id}/release")
        second = client.post(f"{holds_url(w)}/{hold_id}/release")

        assert (first.status_code, second.status_code) == (200, 200)
        assert second.json()["status"] == "RESOLVED"
        assert scalar(
            su, "SELECT count(*) FROM public.audit_events WHERE workspace_id=%s AND action='mailbox.safety_hold_released'",
            [w.ws],
        ) == 1
        assert pending(su, w) == 0

    def test_a_member_cannot_release(self, su, session_factory, client_as):
        w, hold_id = held_world(su, session_factory)

        response = client_as(w, w.member, "MEMBER").post(f"{holds_url(w)}/{hold_id}/release")

        assert response.status_code == 403
        assert pending(su, w) == 1

    def test_an_unknown_hold_is_a_404(self, su, session_factory, client_as):
        w, _ = held_world(su, session_factory)

        response = client_as(w, w.manager, "MANAGER").post(f"{holds_url(w)}/{uuid.uuid4()}/release")

        assert response.status_code == 404

    def test_a_hold_cannot_be_released_through_another_mailbox_or_workspace(self, su, session_factory, client_as):
        mine, hold_id = held_world(su, session_factory)
        theirs = seed_world(su, running=False, members=1)

        # Their manager, their workspace, my hold id on their mailbox.
        wrong_mailbox = client_as(theirs, theirs.manager, "MANAGER").post(
            f"{holds_url(theirs)}/{hold_id}/release"
        )
        # Their manager reaching for my mailbox.
        wrong_workspace = client_as(theirs, theirs.manager, "MANAGER").post(
            f"{holds_url(theirs, mine.mailbox_id)}/{hold_id}/release"
        )

        assert (wrong_mailbox.status_code, wrong_workspace.status_code) == (404, 404)
        assert pending(su, mine) == 1 and len(holds(su, mine, status="ACTIVE")) == 1

    def test_listing_an_unknown_mailbox_is_a_404(self, su, session_factory, client_as):
        w = seed_world(su, running=False, members=1)

        assert client_as(w, w.manager, "MANAGER").get(holds_url(w, uuid.uuid4())).status_code == 404
