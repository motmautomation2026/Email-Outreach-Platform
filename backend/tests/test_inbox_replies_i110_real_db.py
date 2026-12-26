"""I-110: only answers to emails Outly sent are stored, shown and counted. Against a
REAL PostgreSQL, as the real roles. No email is sent or read.
"""

# ruff: noqa: E402, E501, F811 -- imports follow importorskip; long lines are SQL; fixtures.
from __future__ import annotations

import importlib.util
import json
import sys
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

pytest.importorskip("pgserver")
pytest.importorskip("psycopg")

from app.modules.analytics.repository import AnalyticsRepository
from app.modules.inbox.repository import InboxRepository
from app.modules.inbox.schemas import ConversationFilter
from app.modules.replies.repository import ReplyRepository
from app.modules.replies.service import ReplySyncService
from tests.support.real_seed import _insert
from tests.test_reply_detection_i109_real_db import (
    COLLEAGUE,
    enrollment,
    inbound,
    links,
    replied,
    sent_world,
    store_unresolved,
)
from tests.test_tracking_real_db import (  # noqa: F401 -- fixtures
    SENT_RFC_ID,
    FakeProvider,
    as_api,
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

_PATH = Path(__file__).resolve().parents[1] / "scripts" / "i110_inbox_cleanup.py"
_spec = importlib.util.spec_from_file_location("i110_cleanup", _PATH)
assert _spec and _spec.loader
cleanup = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = cleanup
_spec.loader.exec_module(cleanup)

DAY = timedelta(days=1)
LEAD = "lead0@target0.test"
NOTICE = "Warning: lead0@target0.test - User unknown!"
MDAEMON = "mdaemon@target0.test"


def replica(su, sql: str, params: list) -> None:
    su.execute("SET session_replication_role = replica")
    su.execute(sql, params)
    su.execute("SET session_replication_role = origin")


def checkpoint(su, w) -> dict:
    return json.loads(scalar(su, "SELECT cursor_data FROM public.mailbox_sync_states WHERE mailbox_id=%s", [w.mailbox_id]))


def stored(su, w) -> int:
    return scalar(su, "SELECT count(*) FROM public.inbound_messages WHERE mailbox_id=%s", [w.mailbox_id])


def suppressed(su, w) -> list[str]:
    return [
        r[0]
        for r in su.execute(
            "SELECT ra.canonical_address FROM public.suppressions s JOIN public.recipient_addresses ra ON ra.id = s.address_id WHERE s.workspace_id=%s AND s.status='ACTIVE'",
            [w.ws],
        ).fetchall()
    ]


def follow_up(su, w) -> str:
    return scalar(su, "SELECT status FROM public.messages WHERE id=%s", [w.follow_up_id])


def analytics(session_factory, w) -> dict:
    with session_factory() as session:
        as_api(session, w)
        return AnalyticsRepository(session).get_campaign_analytics(w.ws, w.campaign_id)


def overview(session_factory, w, start=None) -> dict:
    now = datetime.now(UTC)
    with session_factory() as session:
        as_api(session, w)
        return AnalyticsRepository(session).get_workspace_overview(
            workspace_id=w.ws, start_date=start or now - 7 * DAY, end_date=now + timedelta(minutes=1)
        )


def inbox(session_factory, w, **kwargs):
    with session_factory() as session:
        as_api(session, w)
        return InboxRepository(session).list_conversations(workspace_id=w.ws, **kwargs)


def second_lead(su, w) -> uuid.UUID:
    """Another lead of the campaign, emailed as well. Returns the enrollment."""
    enrollment_id, now = uuid.uuid4(), datetime.now(UTC)
    su.execute("SET session_replication_role = replica")
    _insert(
        su, "campaign_enrollments", id=enrollment_id, workspace_id=w.ws, campaign_id=w.campaign_id, audience_id=w.audience_id,
        audience_member_id=uuid.uuid4(), sequence_id=w.sequence_id, lead_id=uuid.uuid4(), address_id=uuid.uuid4(),
        frozen_destination="two@target0.test", state="ACTIVE", next_step_id=w.step2, next_sequence_position=3,
        assigned_mailbox_id=w.mailbox_id, frozen_variables={},
    )  # fmt: skip
    _insert(
        su, "messages", id=uuid.uuid4(), workspace_id=w.ws, purpose="CAMPAIGN", campaign_id=w.campaign_id, enrollment_id=enrollment_id,
        sequence_id=w.sequence_id, step_id=w.step1, mailbox_id=w.mailbox_id, address_id=w.address_ids[0], status="SENT",
        accepted_at=now, due_at=now, anchor_at=now, rendered_at=now, content_subject="Quick idea", content_body_html="<p>Hi</p>",
        content_digest="a" * 64, frozen_sender_address="sender@acme.test", frozen_destination="two@target0.test", rfc_message_id="<second@acme.test>",
    )  # fmt: skip
    su.execute("SET session_replication_role = origin")
    return enrollment_id


class TestOnlyAnswersAreStored:
    @pytest.mark.parametrize(
        "message",
        [
            reply_message(in_reply_to="<team-thread@else.test>", sender=COLLEAGUE),
            reply_message(in_reply_to=None, sender=LEAD, subject="Unrelated question"),
            reply_message(in_reply_to="<team-thread@else.test>", sender=LEAD),
        ],
        ids=["stranger", "lead-new-mail", "lead-other-thread"],
    )
    def test_unrelated_mail_leaves_no_trace(self, session_factory, su, message):
        w = sent_world(su)
        result, _ = run_sync(session_factory, w, [page(message)])
        assert (result.status, result.messages_persisted) == ("CURRENT", 0)
        assert stored(su, w) == 0
        assert scalar(su, "SELECT count(*) FROM public.conversations WHERE workspace_id=%s", [w.ws]) == 0
        assert checkpoint(su, w)["pending"] == []
        assert enrollment(su, w) == ("ACTIVE", None)

    def test_an_answer_to_two_leads_is_shown_unlinked_and_never_counted(self, session_factory, su):
        w = sent_world(su)
        second_lead(su, w)
        message = replace(reply_message(sender=COLLEAGUE), references=[SENT_RFC_ID, "<second@acme.test>"], in_reply_to=None)
        run_sync(session_factory, w, [page(message)])
        assert inbound(su, w) == [("MATCHED", "HUMAN_REPLY")]
        assert {link[3] for link in links(su, w)} == {"CANDIDATE"}
        [item] = inbox(session_factory, w, filter_mode=ConversationFilter.UNLINKED).items
        assert item.is_linked is False
        assert replied(session_factory, w) == 0 and enrollment(su, w) == ("ACTIVE", None)

    def test_a_send_test_reply_is_shown_as_test_and_never_counted(self, session_factory, su):
        w = sent_world(su)
        su.execute("SET session_replication_role = replica")
        _insert(
            su, "messages", id=uuid.uuid4(), workspace_id=w.ws, purpose="CONTROLLED_TEST", controlled_send_authorization_id=uuid.uuid4(),
            mailbox_id=w.mailbox_id, address_id=w.address_ids[0], rfc_message_id="<test-1@acme.test>",
        )  # fmt: skip
        su.execute("SET session_replication_role = origin")
        run_sync(session_factory, w, [page(reply_message(in_reply_to="<test-1@acme.test>", sender=COLLEAGUE))])
        [item] = inbox(session_factory, w).items
        assert (item.is_linked, item.is_test_reply) == (False, True)
        assert replied(session_factory, w) == 0 and enrollment(su, w) == ("ACTIVE", None)


class Rereadable(FakeProvider):
    """A mailbox whose messages can be read again by id."""

    def __init__(self, pages, *messages) -> None:
        super().__init__(pages)
        self.messages = {m.provider_message_id: m for m in messages}
        self.fetched: list[str] = []

    def fetch_inbound_message(self, credential, provider_message_id):
        self.fetched.append(provider_message_id)
        return self.messages.get(provider_message_id)


def sync_with(session_factory, w, provider) -> None:
    with session_factory() as session, patch(
        "app.modules.replies.service.decrypt_credentials", return_value={"password": "x"}
    ):
        result = ReplySyncService(session, providers={"SMTP": provider}).sync_mailbox(workspace_id=w.ws, mailbox_id=w.mailbox_id)
    assert result.status == "CURRENT", result.error


class TestLateMatch:
    """The reply arrives before the Message-ID of the email it answers is recorded."""

    def early(self, session_factory, su):
        w = sent_world(su)
        replica(su, "UPDATE public.messages SET rfc_message_id=NULL WHERE id=%s", [w.message1_id])
        message = reply_message("early", sender=COLLEAGUE, body="secret text")
        sync_with(session_factory, w, Rereadable([page(message)], message))
        return w, message

    def test_only_header_ids_are_kept_and_the_reply_is_read_again_once_it_matches(self, session_factory, su):
        w, message = self.early(session_factory, su)
        assert stored(su, w) == 0 and inbox(session_factory, w).items == []
        [item] = checkpoint(su, w)["pending"]
        assert set(item) == {"provider_message_id", "header_ids", "since"}
        assert item["header_ids"] == [SENT_RFC_ID]
        raw = json.dumps(checkpoint(su, w))
        assert "secret" not in raw and COLLEAGUE not in raw

        replica(su, "UPDATE public.messages SET rfc_message_id=%s WHERE id=%s", [SENT_RFC_ID, w.message1_id])
        provider = Rereadable([page()], message)
        sync_with(session_factory, w, provider)
        assert provider.fetched == ["early"]
        assert inbound(su, w) == [("MATCHED", "HUMAN_REPLY")]
        assert scalar(su, "SELECT content_text FROM public.inbound_messages WHERE mailbox_id=%s", [w.mailbox_id]) == "secret text"
        assert enrollment(su, w) == ("STOPPED", "REPLIED")
        assert checkpoint(su, w)["pending"] == []

    def test_it_is_forgotten_after_seven_days(self, session_factory, su):
        w, message = self.early(session_factory, su)
        data = checkpoint(su, w)
        data["pending"][0]["since"] = (datetime.now(UTC) - 7 * DAY - timedelta(minutes=1)).isoformat()
        replica(su, "UPDATE public.mailbox_sync_states SET cursor_data=%s WHERE mailbox_id=%s", [json.dumps(data), w.mailbox_id])
        replica(su, "UPDATE public.messages SET rfc_message_id=%s WHERE id=%s", [SENT_RFC_ID, w.message1_id])
        provider = Rereadable([page()], message)
        sync_with(session_factory, w, provider)
        assert provider.fetched == [] and stored(su, w) == 0
        assert checkpoint(su, w)["pending"] == []


class TestRescan:
    def test_the_same_reply_is_never_stored_or_counted_twice(self, session_factory, su):
        """Reconnect or cursor reset: read again, also under a new provider id."""
        w = sent_world(su)
        first = reply_message("in-1")
        run_sync(session_factory, w, [page(first)])
        replica(su, "UPDATE public.mailbox_sync_states SET cursor_data=NULL, status='RESYNC_REQUIRED' WHERE mailbox_id=%s", [w.mailbox_id])
        moved = replace(first, provider_message_id="other-id-after-a-move")
        result, _ = run_sync(session_factory, w, [page(first, moved)])
        assert (result.messages_persisted, result.messages_deduplicated) == (0, 2)
        assert stored(su, w) == 1 and replied(session_factory, w) == 1
        assert scalar(su, "SELECT count(*) FROM public.conversations WHERE workspace_id=%s", [w.ws]) == 1

    def test_the_date_is_the_providers(self, session_factory, su):
        w = sent_world(su)
        at = (datetime.now(UTC) - 20 * DAY).replace(microsecond=0)
        run_sync(session_factory, w, [page(replace(reply_message(), received_at=at))])
        [item] = inbox(session_factory, w).items
        assert item.latest_activity_at == at
        # Not a reply "of the last 7 days", although it was read just now.
        assert overview(session_factory, w)["replies"] == 0
        month = overview(session_factory, w, start=at - DAY)
        assert month["replies"] == 1
        assert [d["date"] for d in month["trend"] if d["replies"]] == [at.strftime("%Y-%m-%d")]

    @pytest.mark.parametrize(
        ("quotes_us", "age", "state"),
        [(False, DAY, "ACTIVE"), (True, DAY, "STOPPED"), (False, -timedelta(minutes=5), "STOPPED")],
        ids=["old-thread-only", "old-quoting-us", "new-thread-only"],
    )
    def test_an_old_message_stops_a_sequence_only_if_it_quotes_us(self, session_factory, su, quotes_us, age, state):
        w = sent_world(su, thread_ref="thread-5")
        old = reply_message(in_reply_to=SENT_RFC_ID if quotes_us else None, thread_id="thread-5")
        run_sync(session_factory, w, [page(replace(old, received_at=datetime.now(UTC) - age))])
        assert enrollment(su, w)[0] == state


class TestInboxShowsMatchedOnly:
    def test_an_unresolved_row_is_invisible_everywhere(self, session_factory, su):
        w, other = sent_world(su), sent_world(su)
        hidden = store_unresolved(su, w, subject="Budget planning")
        cid = scalar(su, "SELECT conversation_id FROM public.inbound_messages WHERE id=%s", [hidden])
        assert inbox(session_factory, w).items == [] and inbox(session_factory, w).unread_count == 0
        assert inbox(session_factory, w, search_query="Budget").items == []
        with session_factory() as session:
            as_api(session, w)
            assert InboxRepository(session).get_conversation(workspace_id=w.ws, conversation_id=cid) is None

        replica(su, "UPDATE public.inbound_messages SET association_status='MATCHED' WHERE id=%s", [hidden])
        assert [i.id for i in inbox(session_factory, w, search_query="Budget").items] == [cid]
        with session_factory() as session:  # another tenant who knows the id
            as_api(session, other)
            assert InboxRepository(session).get_conversation(workspace_id=other.ws, conversation_id=cid) is None

    def test_an_unresolved_row_inside_a_replys_conversation_is_hidden(self, session_factory, su):
        w = sent_world(su)
        run_sync(session_factory, w, [page(reply_message())])
        cid = scalar(su, "SELECT id FROM public.conversations WHERE workspace_id=%s", [w.ws])
        extra = store_unresolved(su, w, subject="Private")
        replica(su, "UPDATE public.inbound_messages SET conversation_id=%s, received_at=now() + interval '1 minute' WHERE id=%s", [cid, extra])
        [item] = inbox(session_factory, w).items
        assert item.subject == "Re: Quick idea" and item.message_count == 2  # our email and the reply
        assert inbox(session_factory, w, search_query="Private").items == []
        with session_factory() as session:
            as_api(session, w)
            detail = InboxRepository(session).get_conversation(workspace_id=w.ws, conversation_id=cid)
        assert "Private" not in detail.model_dump_json()


class TestCounts:
    def test_leads_are_counted_not_messages_and_auto_replies_apart(self, session_factory, su):
        w = sent_world(su)
        second = second_lead(su, w)
        auto = replace(
            reply_message("ooo", in_reply_to="<second@acme.test>", sender="two@target0.test", subject="Automatic reply"),
            headers={"auto-submitted": "auto-replied"},
        )
        run_sync(session_factory, w, [page(reply_message("a"), reply_message("b"), reply_message("c"), auto)])
        stats = analytics(session_factory, w)
        assert (stats["replied"], stats["replied_with_auto"]) == (1, 2)
        assert (stats["unique_recipients_contacted"], stats["reply_rate"]) == (2, 50.0)

        total = overview(session_factory, w)
        assert (total["replies"], total["replies_with_auto"], total["reply_rate"]) == (1, 2, 50.0)
        assert sum(d["replies"] for d in total["trend"]) == 1
        assert [(c["replies"], c["reply_rate"]) for c in total["top_campaigns"]] == [(1, 50.0)]
        assert [(m["replies"], m["reply_rate"]) for m in total["top_mailboxes"]] == [(1, 50.0)]
        assert scalar(su, "SELECT state FROM public.campaign_enrollments WHERE id=%s", [second]) == "ACTIVE"

    def test_a_rate_never_exceeds_100(self, session_factory, su):
        """The reply is in the window, the email it answers is older."""
        w = sent_world(su)
        second_lead(su, w)
        run_sync(session_factory, w, [page(reply_message("a"), reply_message("b", in_reply_to="<second@acme.test>", sender="two@target0.test"))])
        replica(su, "UPDATE public.messages SET accepted_at = now() - interval '30 days' WHERE id=%s", [w.message1_id])
        total = overview(session_factory, w)
        assert (total["replies"], total["reply_rate"]) == (2, 100.0)

    def test_nothing_is_counted_for_another_tenant(self, session_factory, su):
        w, other = sent_world(su), sent_world(su, rfc_id="<other@acme.test>")
        run_sync(session_factory, w, [page(reply_message())])
        with session_factory() as session:
            as_api(session, other)
            repo = AnalyticsRepository(session)
            assert repo.get_campaign_analytics(w.ws, w.campaign_id) is None
        assert overview(session_factory, other)["replies"] == 0


class TestUserUnknown:
    def test_the_named_address_is_suppressed_and_its_follow_ups_stop(self, session_factory, su):
        w = sent_world(su)
        run_sync(session_factory, w, [page(reply_message(in_reply_to=None, sender=MDAEMON, subject=NOTICE))])
        assert suppressed(su, w) == [LEAD]
        assert enrollment(su, w)[0] == "STOPPED"
        assert follow_up(su, w) in ("CANCELLED", "SKIPPED")
        assert stored(su, w) == 0 and replied(session_factory, w) == 0
        assert analytics(session_factory, w)["hard_bounced"] == 1

    def test_an_address_we_never_emailed_changes_nothing(self, session_factory, su):
        w = sent_world(su)
        subject = "Warning: someone.else@target0.test - User unknown!"
        run_sync(session_factory, w, [page(reply_message(sender=MDAEMON, subject=subject))])  # even when it quotes us
        assert suppressed(su, w) == []
        assert enrollment(su, w) == ("ACTIVE", None) and follow_up(su, w) == "PLANNED"

    def test_a_released_address_stays_released_when_the_notice_is_read_again(self, session_factory, su):
        w = sent_world(su)
        notice = reply_message(in_reply_to=None, sender=MDAEMON, subject=NOTICE)
        run_sync(session_factory, w, [page(notice)])
        replica(su, "UPDATE public.suppressions SET status='RELEASED', released_at=now(), release_actor_id=%s, release_audit_id=gen_random_uuid() WHERE workspace_id=%s", [w.owner, w.ws])
        run_sync(session_factory, w, [page(notice)])
        assert suppressed(su, w) == []


class TestStaleSync:
    def stale(self, session_factory, w):
        with session_factory() as session:
            rows = ReplyRepository(session).find_stale_syncs(cutoff=datetime.now(UTC) - timedelta(minutes=30))
        return [r for r in rows if r["workspace_id"] == w.ws]

    def test_only_a_connected_mailbox_without_a_recent_complete_sync(self, session_factory, su):
        w = sent_world(su)
        run_sync(session_factory, w, [page()])
        assert self.stale(session_factory, w) == []
        replica(su, "UPDATE public.mailbox_sync_states SET last_complete_at = now() - interval '31 minutes' WHERE mailbox_id=%s", [w.mailbox_id])
        # One page of a long catch-up is not a complete sync.
        run_sync(session_factory, w, [page(more=True)] * 10)
        assert [r["mailbox_id"] for r in self.stale(session_factory, w)] == [w.mailbox_id]
        run_sync(session_factory, w, [page()])
        assert self.stale(session_factory, w) == []
        replica(su, "UPDATE public.mailbox_sync_states SET last_complete_at = NULL, created_at = now() - interval '1 day' WHERE mailbox_id=%s", [w.mailbox_id])
        assert len(self.stale(session_factory, w)) == 1
        replica(su, "UPDATE public.mailboxes SET connection_state='RECONNECT_REQUIRED', connected_generation=NULL WHERE id=%s", [w.mailbox_id])
        assert self.stale(session_factory, w) == []


class TestCleanupScript:
    def content(self, su, inbound_id):
        return su.execute(
            "SELECT association_status, classification, participants, subject, content_text, in_reply_to FROM public.inbound_messages WHERE id=%s",
            [inbound_id],
        ).fetchone()

    def world(self, session_factory, su):
        w = sent_world(su)
        junk = store_unresolved(su, w, in_reply_to="<team@else.test>", sender="partner@else.test", subject="Invoice", age=40 * DAY)
        su.execute("UPDATE public.inbound_messages SET content_text='private' WHERE id=%s", [junk])
        late = sent_world(su)
        reply = store_unresolved(su, late)
        dead = sent_world(su)
        replica(su, "UPDATE public.messages SET accepted_at = now() - interval '40 days' WHERE id=%s", [dead.message1_id])
        notice = store_unresolved(su, dead, in_reply_to=None, sender=MDAEMON, subject=NOTICE, classification="AUTOMATED", age=39 * DAY)
        return (w, junk), (late, reply), (dead, notice)

    def test_dry_run_changes_nothing_then_apply_and_repeat(self, session_factory, su):
        (w, junk), (late, reply), (dead, notice) = self.world(session_factory, su)
        before = [self.content(su, i) for i in (junk, reply, notice)]

        report = cleanup.run(session_factory, apply=False)
        assert [self.content(su, i) for i in (junk, reply, notice)] == before
        assert suppressed(su, dead) == [] and enrollment(su, late) == ("ACTIVE", None)
        assert junk in {r.inbound_id for r in report.purged} and reply not in {r.inbound_id for r in report.purged}
        assert [(r.inbound_id, r.stopped) for r in report.matched if r.workspace_id == late.ws] == [(reply, 1)]
        [found] = [r for r in report.bounced if r.workspace_id == dead.ws]
        assert (found.inbound_id, found.address, found.suppressed, found.stopped) == (notice, LEAD, True, 1)

        cleanup.run(session_factory, apply=True)
        assert self.content(su, junk) == ("UNRESOLVED", "HUMAN_REPLY", {}, None, None, "<team@else.test>")
        assert self.content(su, reply)[0] == "MATCHED" and self.content(su, reply)[3] is not None
        assert enrollment(su, late) == ("STOPPED", "REPLIED")
        assert suppressed(su, dead) == [LEAD] and enrollment(su, dead)[0] == "STOPPED"
        assert follow_up(su, dead) in ("CANCELLED", "SKIPPED")
        assert self.content(su, notice)[:5] == ("UNRESOLVED", "BOUNCE", {}, None, None)

        again = cleanup.run(session_factory, apply=True)
        ours = {w.ws, late.ws, dead.ws}
        assert not [r for r in again.bounced + again.matched + again.purged if r.workspace_id in ours]
        run_sync(session_factory, w, [page()])  # the live sweep leaves a purged row alone
        assert self.content(su, junk)[0] == "UNRESOLVED"

    def test_a_notice_counted_as_a_reply_no_longer_counts(self, session_factory, su):
        w = sent_world(su, thread_ref="thread-n")
        run_sync(session_factory, w, [page(reply_message(in_reply_to=None, thread_id="thread-n"))])
        assert replied(session_factory, w) == 1
        su.execute(
            "UPDATE public.inbound_messages SET subject=%s, participants=jsonb_build_object('from', jsonb_build_object('address', %s::text)) WHERE mailbox_id=%s",
            [NOTICE, MDAEMON, w.mailbox_id],
        )
        cleanup.run(session_factory, apply=True)
        assert replied(session_factory, w) == 0 and inbox(session_factory, w).items == []
        assert scalar(su, "SELECT count(*) FROM public.recipient_outcomes WHERE workspace_id=%s AND kind='REPLIED'", [w.ws]) == 0
        assert suppressed(su, w) == [LEAD]

    def test_a_login_that_cannot_erase_is_refused(self, session_factory):
        with session_factory() as session:
            cleanup.check_role(session)
            session.execute(cleanup.text("SET LOCAL ROLE app_worker_sync"))
            with pytest.raises(cleanup.WrongRole):
                cleanup.check_role(session)
