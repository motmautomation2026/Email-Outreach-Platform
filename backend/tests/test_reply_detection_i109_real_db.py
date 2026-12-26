"""I-109: replies that quote our Message-ID are matched whatever the enrollment
state, delivery notices never count as replies, and the backfill repairs stored
rows. Against a REAL PostgreSQL, as the real roles. No email is sent or read.
"""

# ruff: noqa: E402, E501, F811 -- imports follow importorskip; long lines are SQL; fixtures.
from __future__ import annotations

import importlib.util
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

pytest.importorskip("pgserver")
pytest.importorskip("psycopg")

from app.modules.analytics.repository import AnalyticsRepository
from app.modules.inbox.repository import InboxRepository
from tests.test_tracking_real_db import (  # noqa: F401 -- fixtures
    SENT_RFC_ID,
    as_api,
    connect_mailbox,
    engine,
    page,
    reply_message,
    run_sync,
    scalar,
    seed_sent_world,
    session_factory,
    su,
    uri,
)

pytestmark = pytest.mark.filterwarnings("ignore")

_PATH = Path(__file__).resolve().parents[1] / "scripts" / "i109_reply_backfill.py"
_spec = importlib.util.spec_from_file_location("i109_backfill", _PATH)
assert _spec and _spec.loader
backfill = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = backfill
_spec.loader.exec_module(backfill)

NOTICES = (
    "Warning: x@y - User unknown!",
    "Expired: An Additional Source for Industrial Ball Valves",
)
COLLEAGUE = "colleague@target0.test"
EXCHANGE_SYSTEM = "systemmailbox{1f05a927-89c0-4725-adca-4527114196a1}@nmdc.co.in"


def sent_world(su, state: str = "ACTIVE", stop_reason: str | None = None, **kwargs):
    w = seed_sent_world(su, **kwargs)
    connect_mailbox(su, w)
    if state != "ACTIVE":
        su.execute("SET session_replication_role = replica")
        su.execute(
            "UPDATE public.campaign_enrollments SET state=%s, stop_reason=%s, next_step_id=NULL WHERE id=%s",
            [state, stop_reason, w.enrollment_id],
        )
        su.execute("SET session_replication_role = origin")
    return w


def enrollment(su, w):
    return su.execute(
        "SELECT state, stop_reason FROM public.campaign_enrollments WHERE id=%s", [w.enrollment_id]
    ).fetchone()


def inbound(su, w):
    return su.execute(
        "SELECT association_status, classification FROM public.inbound_messages WHERE mailbox_id=%s", [w.mailbox_id]
    ).fetchall()


def links(su, w):
    return su.execute(
        "SELECT outbound_message_id, campaign_id, enrollment_id, status FROM public.inbound_outreach_links WHERE workspace_id=%s",
        [w.ws],
    ).fetchall()


def replied(session_factory, w) -> int:
    with session_factory() as session:
        as_api(session, w)
        return AnalyticsRepository(session).get_campaign_analytics(w.ws, w.campaign_id)["replied"]


def store_unresolved(
    su,
    w,
    *,
    sender: str = COLLEAGUE,
    subject: str = "Re: Quick idea",
    in_reply_to: str | None = SENT_RFC_ID,
    references: str | None = None,
    classification: str = "HUMAN_REPLY",
    age: timedelta = timedelta(),
) -> uuid.UUID:
    """An inbound row as the previous code left it."""
    conv, inbound_id = uuid.uuid4(), uuid.uuid4()
    at = datetime.now(UTC) - age
    su.execute(
        "INSERT INTO public.conversations (id, workspace_id, mailbox_id, local_anchor_id, latest_activity_at) VALUES (%s,%s,%s,%s,%s)",
        [conv, w.ws, w.mailbox_id, str(conv), at],
    )
    su.execute(
        """INSERT INTO public.inbound_messages
           (id, workspace_id, mailbox_id, conversation_id, connection_generation, provider_message_id,
            in_reply_to, references_header, participants, subject, received_at, observed_at,
            classification, association_status)
           VALUES (%s,%s,%s,%s,1,%s,%s,%s,jsonb_build_object('from', jsonb_build_object('address', %s::text)),%s,%s,%s,%s,'UNRESOLVED')""",
        [inbound_id, w.ws, w.mailbox_id, conv, str(inbound_id), in_reply_to, references, sender, subject, at, at, classification],
    )
    return inbound_id


class TestReplyAfterTheSequenceEnded:
    @pytest.mark.parametrize("sender", ["lead0@target0.test", COLLEAGUE])
    @pytest.mark.parametrize(
        ("state", "reason"),
        [("COMPLETED", None), ("FAILED", None), ("STOPPED", "UNSUBSCRIBED")],
    )
    def test_is_linked_counted_and_listed_without_touching_the_enrollment(
        self, session_factory, su, state, reason, sender
    ):
        w = sent_world(su, state, reason)
        result, _ = run_sync(session_factory, w, [page(reply_message(sender=sender))])
        assert result.status == "CURRENT", result.error
        assert (result.replies_matched, result.enrollments_stopped) == (1, 0)
        assert inbound(su, w) == [("MATCHED", "HUMAN_REPLY")]
        assert links(su, w) == [(w.message1_id, w.campaign_id, w.enrollment_id, "CONFIRMED")]
        assert enrollment(su, w) == (state, reason)
        assert replied(session_factory, w) == 1
        with session_factory() as session:
            as_api(session, w)
            listed = InboxRepository(session).list_conversations(workspace_id=w.ws)
        assert [c.is_linked for c in listed.items] == [True]


class TestReplyFromAnotherAddress:
    def test_quoting_our_message_id_stops_an_active_enrollment(self, session_factory, su):
        w = sent_world(su)
        run_sync(session_factory, w, [page(reply_message(sender=COLLEAGUE))])
        assert enrollment(su, w) == ("STOPPED", "REPLIED")
        assert replied(session_factory, w) == 1

    def test_references_alone_are_enough(self, session_factory, su):
        w = sent_world(su, "COMPLETED")
        store_unresolved(su, w, in_reply_to="<unknown@else.test>", references=f"<x@y.test> {SENT_RFC_ID}")
        run_sync(session_factory, w, [page()])
        assert inbound(su, w) == [("MATCHED", "HUMAN_REPLY")]

    def test_a_shared_thread_without_our_message_id_is_not_enough(self, session_factory, su):
        w = sent_world(su, thread_ref="thread-9")
        run_sync(session_factory, w, [page(reply_message(in_reply_to=None, thread_id="thread-9", sender=COLLEAGUE))])
        assert inbound(su, w) == [("UNRESOLVED", "HUMAN_REPLY")]
        assert enrollment(su, w) == ("ACTIVE", None)

    def test_an_erased_lead_is_never_linked_again(self, session_factory, su):
        w = sent_world(su, "STOPPED", "ERASED")
        su.execute("SET session_replication_role = replica")
        su.execute(
            "UPDATE public.messages SET frozen_destination=%s WHERE id=%s",
            [f"erased-{w.enrollment_id}@erased.invalid", w.message1_id],
        )
        su.execute("SET session_replication_role = origin")
        run_sync(session_factory, w, [page(reply_message())])
        assert inbound(su, w) == [("UNRESOLVED", "HUMAN_REPLY")]
        assert links(su, w) == []


def test_old_unmatchable_mail_never_starves_the_sweep(session_factory, su):
    """The sweep takes 50 rows per run; it used to take the same oldest 50 forever."""
    w = sent_world(su, "COMPLETED")
    for _ in range(50):
        store_unresolved(su, w, in_reply_to=None, sender="old@else.test", age=timedelta(days=30))
    late = store_unresolved(su, w, sender="lead0@target0.test")
    run_sync(session_factory, w, [page()])
    assert scalar(su, "SELECT association_status FROM public.inbound_messages WHERE id=%s", [late]) == "MATCHED"


class TestNotices:
    @pytest.mark.parametrize("subject", NOTICES)
    def test_a_notice_in_our_thread_is_linked_but_is_not_a_reply(self, session_factory, su, subject):
        w = sent_world(su, thread_ref="thread-n")
        notice = reply_message(in_reply_to=None, thread_id="thread-n", subject=subject)
        run_sync(session_factory, w, [page(notice)])
        assert inbound(su, w) == [("MATCHED", "AUTOMATED")]
        assert enrollment(su, w) == ("ACTIVE", None)
        assert replied(session_factory, w) == 0

    def test_the_sweep_does_not_count_a_notice_stored_as_human(self, session_factory, su):
        w = sent_world(su)
        store_unresolved(su, w, subject=NOTICES[1], in_reply_to=None, references=SENT_RFC_ID)
        run_sync(session_factory, w, [page()])
        assert inbound(su, w) == [("MATCHED", "AUTOMATED")]
        assert enrollment(su, w) == ("ACTIVE", None)
        assert replied(session_factory, w) == 0

    def test_an_exchange_expiry_quoting_our_message_id_stops_nothing(self, session_factory, su):
        """The production sample, new and already stored as a human reply."""
        fresh, stored = sent_world(su), sent_world(su)
        run_sync(session_factory, fresh, [page(reply_message(subject=NOTICES[1], sender=EXCHANGE_SYSTEM))])
        store_unresolved(su, stored, subject=NOTICES[1], sender=EXCHANGE_SYSTEM)
        report = backfill.run(session_factory, apply=False)
        assert [m.stopped for m in report.matched if m.workspace_id == stored.ws] == [0]
        run_sync(session_factory, stored, [page()])
        for w in (fresh, stored):
            assert inbound(su, w) == [("MATCHED", "AUTOMATED")]
            assert enrollment(su, w) == ("ACTIVE", None)
            assert replied(session_factory, w) == 0


def snapshot(su, w):
    return (
        inbound(su, w),
        links(su, w),
        enrollment(su, w),
        scalar(su, "SELECT count(*) FROM public.recipient_outcomes WHERE workspace_id=%s", [w.ws]),
        scalar(su, "SELECT status FROM public.messages WHERE id=%s", [w.follow_up_id]),
    )


class TestBackfill:
    def of(self, report, w):
        return [r for r in report.matched if r.workspace_id == w.ws], [
            r for r in report.notices if r.workspace_id == w.ws
        ]

    def test_dry_run_reports_and_changes_nothing_then_apply_is_repeatable(self, session_factory, su):
        done, active, other = sent_world(su, "COMPLETED"), sent_world(su), sent_world(su, "COMPLETED")
        for _ in range(60):  # more than one sweep
            store_unresolved(su, done, in_reply_to=None, sender="old@else.test")
        first = store_unresolved(su, done, age=timedelta(days=2))
        store_unresolved(su, active)
        store_unresolved(su, other, in_reply_to="<not-ours@else.test>")
        before = [snapshot(su, w) for w in (done, active, other)]

        report = backfill.run(session_factory, apply=False)
        assert [snapshot(su, w) for w in (done, active, other)] == before
        [match], notices = self.of(report, done)
        assert (match.inbound_id, match.other_sender, match.stopped, notices) == (first, True, 0, [])
        assert [m.stopped for m in self.of(report, active)[0]] == [1]
        assert self.of(report, other) == ([], [])

        backfill.run(session_factory, apply=True)
        assert scalar(su, "SELECT association_status FROM public.inbound_messages WHERE id=%s", [first]) == "MATCHED"
        assert enrollment(su, done) == ("COMPLETED", None)
        assert enrollment(su, active) == ("STOPPED", "REPLIED")
        assert replied(session_factory, done) == replied(session_factory, active) == 1
        assert snapshot(su, other) == before[2]

        again = backfill.run(session_factory, apply=True)
        assert self.of(again, done) == ([], []) and self.of(again, active) == ([], [])

    def test_a_notice_counted_as_a_reply_is_corrected_and_a_real_reply_kept(self, session_factory, su):
        w = sent_world(su, thread_ref="thread-b")
        run_sync(session_factory, w, [page(reply_message("n", in_reply_to=None, thread_id="thread-b", subject="placeholder"))])
        # As the previous classification stored it.
        su.execute("UPDATE public.inbound_messages SET subject=%s WHERE mailbox_id=%s", [NOTICES[0], w.mailbox_id])
        real = sent_world(su)
        run_sync(session_factory, real, [page(reply_message("r"))])
        assert replied(session_factory, w) == replied(session_factory, real) == 1

        backfill.run(session_factory, apply=False)
        assert inbound(su, w) == [("MATCHED", "HUMAN_REPLY")] and replied(session_factory, w) == 1

        report = backfill.run(session_factory, apply=True)
        [notice] = self.of(report, w)[1]
        assert (notice.outcomes_removed, notice.enrollment_stopped) == (1, True)
        assert inbound(su, w) == [("MATCHED", "AUTOMATED")]
        assert replied(session_factory, w) == 0
        assert enrollment(su, w) == ("STOPPED", "REPLIED")  # never restarted by the script
        assert replied(session_factory, real) == 1
        assert inbound(su, real) == [("MATCHED", "HUMAN_REPLY")]

    def test_a_login_that_cannot_delete_outcomes_is_refused(self, session_factory):
        with session_factory() as session:
            backfill.check_role(session)  # the harness login is the database owner
            session.execute(backfill.text("SET LOCAL ROLE app_worker_sync"))
            with pytest.raises(backfill.WrongRole):
                backfill.check_role(session)
