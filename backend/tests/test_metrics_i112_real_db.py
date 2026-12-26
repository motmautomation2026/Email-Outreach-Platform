"""I-112: one definition of every number (docs/product/METRICS.md). The dashboard,
campaign analytics, inbox tabs and campaign list must agree. REAL PostgreSQL, as
app_api. No email is sent.
"""

# ruff: noqa: E402, E501, F811 -- imports follow importorskip; long lines are SQL; fixtures.
from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

pytest.importorskip("pgserver")
psycopg = pytest.importorskip("psycopg")

from fastapi.testclient import TestClient

from app.api.deps import get_verified_principal
from app.core.auth import AuthenticatedPrincipal
from app.core.config import reset_settings_cache
from app.main import create_app
from app.modules.analytics.repository import AnalyticsRepository
from app.modules.analytics.schemas import AttentionKind, DashboardOut, Period
from app.modules.analytics.service import period_window
from app.modules.inbox.repository import InboxRepository
from app.modules.inbox.schemas import ConversationFilter, InboxTab
from tests.support.real_pg import MIGRATOR, as_user, throwaway_database
from tests.support.real_seed import World, _insert, seed_world
from tests.test_tracking_real_db import (  # noqa: F401 -- fixtures
    as_api,
    engine,
    session_factory,
    su,
)

pytestmark = pytest.mark.filterwarnings("ignore")

HOUR, DAY = timedelta(hours=1), timedelta(days=1)
# Saturday 26 December, 12:00 in Kolkata.
NOON = datetime(2026, 12, 26, 6, 30, tzinfo=UTC)


@pytest.fixture(scope="module")
def uri():
    with throwaway_database(supabase_like=True) as value:
        yield value


class Outreach:
    """A workspace whose history is written directly, at chosen times."""

    def __init__(self, su: Any, members: int = 8) -> None:
        self.su = su
        self.w: World = seed_world(su, running=True, members=members, enroll_first=False)
        self.ws, self.campaign, self.mailbox = self.w.ws, self.w.campaign_id, self.w.mailbox_id

    def insert(self, table: str, **values: Any) -> uuid.UUID:
        values = {"id": uuid.uuid4(), "workspace_id": self.ws, **values}
        self.su.execute("SET session_replication_role = replica")
        _insert(self.su, table, **values)
        self.su.execute("SET session_replication_role = origin")
        return values["id"]

    def set(self, sql: str, *params: Any) -> None:
        self.su.execute("SET session_replication_role = replica")
        self.su.execute(sql, list(params))
        self.su.execute("SET session_replication_role = origin")

    def new_mailbox(self, address: str) -> uuid.UUID:
        return self.insert("mailboxes", provider="SMTP", original_address=address)

    def new_campaign(self, name: str) -> uuid.UUID:
        return self.insert(
            "campaigns", name=name, creator_id=self.w.owner, status="RUNNING", planning_status="READY", activation_id=uuid.uuid4(),
            draft_sequence_id=self.w.sequence_id, activated_sequence_id=self.w.sequence_id, activated_audience_id=self.w.audience_id,
            current_settings_id=self.w.settings_id, start_at=NOON - 30 * DAY,
        )  # fmt: skip

    def connect(self, mailbox: uuid.UUID, state: str = "CONNECTED") -> None:
        self.set("UPDATE public.mailboxes SET connection_state=%s, connected_generation=%s, provider_account_id=id::text, created_at=%s WHERE id=%s",
                 state, 1 if state == "CONNECTED" else None, NOON - DAY, mailbox)

    def enroll(self, lead: int, campaign: uuid.UUID | None = None, mailbox: uuid.UUID | None = None) -> uuid.UUID:
        return self.insert(
            "campaign_enrollments", campaign_id=campaign or self.campaign, audience_id=self.w.audience_id,
            audience_member_id=uuid.uuid4() if campaign else self.w.member_ids[lead], sequence_id=self.w.sequence_id,
            lead_id=self.w.lead_ids[lead], address_id=self.w.address_ids[lead], frozen_destination=f"lead{lead}@target{lead}.test",
            state="ACTIVE", next_step_id=self.w.step2, next_sequence_position=3, assigned_mailbox_id=mailbox or self.mailbox,
            frozen_variables={},
        )  # fmt: skip

    def email(self, enrollment: uuid.UUID, at: datetime, *, step: uuid.UUID | None = None, campaign: uuid.UUID | None = None,
              mailbox: uuid.UUID | None = None, status: str = "SENT", purpose: str = "CAMPAIGN") -> uuid.UUID:  # fmt: skip
        if purpose == "CONTROLLED_TEST":
            outreach: dict[str, Any] = {"controlled_send_authorization_id": uuid.uuid4()}
        else:
            outreach = {"campaign_id": campaign or self.campaign, "enrollment_id": enrollment, "sequence_id": self.w.sequence_id, "step_id": step or self.w.step1}
        return self.insert(
            "messages", purpose=purpose, **outreach, mailbox_id=mailbox or self.mailbox,
            address_id=self.w.address_ids[0], status=status, accepted_at=at if status == "SENT" else None, due_at=at, anchor_at=at,
            rendered_at=at, content_subject="Quick idea", content_body_html="<p>Hi</p>", content_digest="a" * 64,
            frozen_destination="x@target.test", frozen_sender_address="sender@acme.test", rfc_message_id=f"<{uuid.uuid4()}@acme.test>",
        )  # fmt: skip

    def answer(self, message: uuid.UUID, enrollment: uuid.UUID | None, at: datetime, *, kind: str | None = "HUMAN_REPLY",
               campaign: uuid.UUID | None = None, mailbox: uuid.UUID | None = None, conversation: uuid.UUID | None = None,
               sender: str = "lead@target.test", matched: bool = True, text: str = "Sounds good") -> uuid.UUID:  # fmt: skip
        mailbox = mailbox or self.mailbox
        if conversation is None:
            conversation = uuid.uuid4()
            self.insert("conversations", id=conversation, mailbox_id=mailbox, provider_thread_id=str(conversation), latest_activity_at=at)
        inbound = self.insert(
            "inbound_messages", mailbox_id=mailbox, conversation_id=conversation, connection_generation=1, provider_message_id=str(uuid.uuid4()),
            subject="Re: Quick idea", content_text=text, participants={"from": {"address": sender, "name": "Lee"}}, received_at=at,
            association_status="MATCHED" if matched else "UNRESOLVED", classification=kind,
        )  # fmt: skip
        if matched and enrollment:
            self.insert(
                "inbound_outreach_links", mailbox_id=mailbox, inbound_message_id=inbound, outbound_message_id=message,
                campaign_id=campaign or self.campaign, enrollment_id=enrollment, evidence_type="IN_REPLY_TO", confidence="HIGH",
                status="CONFIRMED", matched_at=at,
            )  # fmt: skip
        return conversation

    def event(self, message: uuid.UUID, at: datetime, kind: str, **values: Any) -> None:
        self.insert("message_events", message_id=message, kind=kind, source="DSN" if kind == "BOUNCED" else "PIXEL",
                    first_occurred_at=at, last_occurred_at=at, **values)

    def bounce(self, message: uuid.UUID, at: datetime, bounce_type: str = "HARD") -> None:
        self.event(message, at, "BOUNCED", bounce_type=bounce_type)

    def open(self, message: uuid.UUID, at: datetime, *, person: bool = True) -> None:
        self.event(message, at, "OPENED", qualified_at=at if person else None, qualified_count=int(person))

    def unsubscribe(self, enrollment: uuid.UUID, at: datetime) -> None:
        self.insert("recipient_outcomes", enrollment_id=enrollment, kind="UNSUBSCRIBED", source_key=str(uuid.uuid4()), occurred_at=at)


def dashboard(session_factory, o: Outreach, period: Period = Period.LAST_7_DAYS, *, now: datetime = NOON,
              start: date | None = None, end: date | None = None) -> DashboardOut:  # fmt: skip
    with session_factory() as session:
        as_api(session, o.w)
        return AnalyticsRepository(session).dashboard(o.ws, period_window(period, start, end, now), now=now, opens_tracked=True)


def campaign(session_factory, o: Outreach, campaign_id=None, period: Period = Period.ALL, *, now: datetime = NOON):
    with session_factory() as session:
        as_api(session, o.w)
        return AnalyticsRepository(session).campaign(o.ws, campaign_id or o.campaign, period_window(period, None, None, now))


def inbox(session_factory, o: Outreach, tab: InboxTab = InboxTab.REPLIES, **kwargs):
    with session_factory() as session:
        as_api(session, o.w)
        return InboxRepository(session).list_conversations(workspace_id=o.ws, tab=tab, **kwargs)


def kinds(board: DashboardOut) -> list[AttentionKind]:
    return [a.kind for a in board.attention]


@pytest.fixture()
def client(uri, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", as_user(uri, MIGRATOR))
    reset_settings_cache()
    app = create_app()

    def as_member(o: Outreach) -> TestClient:
        app.dependency_overrides[get_verified_principal] = lambda: AuthenticatedPrincipal(user_id=o.w.member, email=None)
        return TestClient(app, raise_server_exceptions=False)

    yield as_member
    reset_settings_cache()


def busy_week(su, now: datetime, *, extra_reply: bool = False) -> Outreach:
    """Every awkward case at once. Eight leads contacted; the comments say how each counts."""
    o = Outreach(su)
    at = now - 2 * DAY
    other = o.new_mailbox("second@acme.test")
    first = [o.enroll(i, mailbox=other if i == 7 else None) for i in range(8)]
    mail = [o.email(e, at, mailbox=other if i == 7 else None) for i, e in enumerate(first)]
    o.email(first[0], at + DAY, step=o.w.step2)  # a follow-up: one more email, same lead
    o.email(first[0], at, purpose="CONTROLLED_TEST")  # Send test: not outreach
    o.email(first[1], at, step=o.w.step2, status="UNKNOWN_OUTCOME")  # not confirmed as sent

    # Lead 0 replied, then a CC'd colleague did, and a reconnect stored the reply twice.
    talk = o.answer(mail[0], first[0], at + HOUR)
    o.answer(mail[0], first[0], at + HOUR, conversation=talk)
    o.answer(mail[0], first[0], at + 2 * HOUR, conversation=talk, sender="colleague@target0.test")
    # Lead 1 replied from another address, in a conversation of its own, after an auto-reply.
    o.answer(mail[1], first[1], at + HOUR, kind="OUT_OF_OFFICE")
    o.answer(mail[1], first[1], at + 3 * HOUR, sender="private@else.test")
    # Leads 2 and 3 only sent automatic answers; 3 sent two.
    o.answer(mail[2], first[2], at + HOUR, kind="OUT_OF_OFFICE")
    auto = o.answer(mail[3], first[3], at + HOUR, kind="AUTOMATED")
    o.answer(mail[3], first[3], at + 2 * HOUR, kind="OUT_OF_OFFICE", conversation=auto)
    # Not an answer to our email: nowhere.
    o.answer(mail[4], None, at + HOUR, matched=False)
    # Lead 4 bounced for good, lead 5 only for now.
    o.bounce(mail[4], at + HOUR)
    o.bounce(mail[5], at + HOUR, "SOFT")
    # Lead 6 opened; a scanner "opened" lead 5's.
    o.open(mail[6], at + HOUR)
    o.open(mail[5], at + HOUR, person=False)
    o.unsubscribe(first[6], at + 2 * HOUR)
    if extra_reply:
        o.answer(mail[7], first[7], at + HOUR, mailbox=other)
    return o


class TestOneDefinition:
    def test_every_page_shows_the_same_numbers_per_workspace(self, su, client):
        """Through the API, two workspaces side by side: same data, same counts,
        and never each other's."""
        now = datetime.now(UTC)
        for o, replies in ((busy_week(su, now), 2), (busy_week(su, now, extra_reply=True), 3)):
            api = client(o)
            base = f"/api/v1/workspaces/{o.ws}"

            def get(path: str, api=api, base=base) -> dict:
                response = api.get(f"{base}{path}")
                assert response.status_code == 200, response.text
                return response.json()

            board = get("/analytics/dashboard")
            totals = board["totals"]
            assert {k: totals[k] for k in ("contacted", "sent", "replies", "auto_replies", "bounces", "opens", "unsubscribes")} == {
                "contacted": 8, "sent": 9, "replies": replies, "auto_replies": 2, "bounces": 1, "opens": 1, "unsubscribes": 1,
            }  # fmt: skip
            assert totals["reply_rate"] == replies * 12.5
            assert (totals["auto_reply_rate"], totals["bounce_rate"]) == (25.0, 12.5)

            # Campaign analytics, for the period and for all time; the campaign's row.
            for period in ("7d", "all"):
                assert get(f"/analytics/campaigns/{o.campaign}?period={period}")["totals"] == totals
            [row] = board["campaigns"]
            assert row["totals"] == totals

            # Steps, mailboxes and days add up to it (leads are in one mailbox each).
            page = get(f"/analytics/campaigns/{o.campaign}")
            for parts in (board["mailboxes"], page["mailboxes"], page["steps"]):
                for key in ("sent", "replies", "auto_replies", "bounces"):
                    assert sum(p["totals"][key] for p in parts) == totals[key], key
            for key in ("sent", "replies", "bounces"):
                assert sum(d[key] for d in board["daily"]) == totals[key], key

            # The inbox: conversations, and the leads in them.
            tabs = get("/inbox/conversations")["tab_counts"]
            assert tabs["REPLIES"] == {"conversations": replies, "leads": replies}
            assert tabs["AUTO"] == {"conversations": 3, "leads": 2}  # lead 1 is a reply
            assert tabs["ALL"] == {"conversations": replies + 3, "leads": replies + 2}
            for tab, count in tabs.items():
                assert len(get(f"/inbox/conversations?tab={tab}")["items"]) == count["conversations"]

            # The campaign list and header.
            [card] = get("/campaigns")["items"]
            stats = card["stats"]
            assert (stats["leads_emailed"], stats["sent"], stats["replied"], stats["bounced"]) == (8, 9, replies, 1)
            assert (stats["reply_rate"], stats["open_rate"]) == (totals["reply_rate"], totals["open_rate"])
            header = get(f"/campaigns/{o.campaign}")["bounce_stats"]
            assert header["bounce_rate"] == card["bounce_stats"]["bounce_rate"] == totals["bounce_rate"]

    def test_a_lead_of_two_campaigns_is_one_lead_of_the_workspace(self, su, session_factory):
        o = Outreach(su)
        second = o.new_campaign("Second")
        for campaign_id in (None, second):
            enrollment = o.enroll(0, campaign_id)
            message = o.email(enrollment, NOON - DAY, campaign=campaign_id)
            o.answer(message, enrollment, NOON - HOUR, campaign=campaign_id)
        board = dashboard(session_factory, o)
        assert (board.totals.contacted, board.totals.sent, board.totals.replies) == (1, 2, 1)
        assert [(c.name, c.totals.contacted, c.totals.replies) for c in board.campaigns] == [("Outbound", 1, 1), ("Second", 1, 1)]

    def test_no_membership_means_no_numbers(self, su, client):
        mine, theirs = busy_week(su, datetime.now(UTC)), Outreach(su)
        api = client(mine)
        for path in ("/analytics/dashboard", f"/analytics/campaigns/{theirs.campaign}", "/inbox/conversations"):
            assert api.get(f"/api/v1/workspaces/{theirs.ws}{path}").status_code in (403, 404)
        # Nor through one's own workspace.
        assert api.get(f"/api/v1/workspaces/{mine.ws}/analytics/campaigns/{theirs.campaign}").status_code == 404


class TestPeriods:
    def test_days_are_the_workspaces_not_utc(self, su, session_factory):
        o = Outreach(su)
        a, b = o.enroll(0), o.enroll(1)
        o.email(a, datetime(2026, 12, 25, 18, 29, tzinfo=UTC))  # 25 Dec 23:59 in Kolkata
        o.email(b, datetime(2026, 12, 25, 18, 31, tzinfo=UTC))  # 26 Dec 00:01
        today = dashboard(session_factory, o, Period.TODAY)
        assert (today.period.timezone, today.period.start_date) == ("Asia/Kolkata", date(2026, 12, 26))
        assert (today.totals.sent, today.previous.sent) == (1, 0)  # yesterday until 12:00
        assert [m.sent_today for m in today.mailboxes] == [1]
        week = {d.date: d.sent for d in dashboard(session_factory, o).daily}
        assert len(week) == 7 and week[date(2026, 12, 25)] == week[date(2026, 12, 26)] == 1

        o.set("UPDATE public.workspaces SET defaults = '{\"timezone\": \"UTC\"}' WHERE id = %s", o.ws)
        assert dashboard(session_factory, o, Period.TODAY).totals.sent == 0
        o.set("UPDATE public.workspaces SET defaults = '{\"timezone\": \"Mars/Base\"}' WHERE id = %s", o.ws)
        assert dashboard(session_factory, o, Period.TODAY).period.timezone == "Asia/Kolkata"

    def test_the_previous_period_ends_at_the_same_time_of_day(self, su, session_factory):
        o = Outreach(su)
        o.email(o.enroll(0), NOON - HOUR)
        o.email(o.enroll(1), NOON - 7 * DAY - HOUR)
        o.email(o.enroll(2), NOON - 7 * DAY - 2 * HOUR)
        o.email(o.enroll(3), NOON - 7 * DAY + HOUR)  # later that day: not comparable yet
        o.email(o.enroll(4), NOON - 15 * DAY)  # older than both
        board = dashboard(session_factory, o)
        assert (board.totals.sent, board.previous.sent) == (1, 2)
        page = campaign(session_factory, o, period=Period.LAST_7_DAYS)
        assert (page.totals, page.previous) == (board.totals, board.previous)
        assert campaign(session_factory, o).previous is None
        assert campaign(session_factory, o).totals.sent == 5

    def test_a_custom_period_that_is_over_is_compared_whole(self, su, session_factory):
        o = Outreach(su)
        o.email(o.enroll(0), datetime(2026, 12, 11, 12, tzinfo=UTC))
        o.email(o.enroll(1), datetime(2026, 12, 9, 17, tzinfo=UTC))
        board = dashboard(session_factory, o, Period.CUSTOM, start=date(2026, 12, 10), end=date(2026, 12, 11))
        assert (board.totals.sent, board.previous.sent, len(board.daily)) == (1, 1, 2)

    def test_an_event_counts_when_it_happened(self, su, session_factory):
        """Sent last month, answered and bounced this week."""
        o = Outreach(su)
        a, b = o.enroll(0), o.enroll(1)
        old, bounced = o.email(a, NOON - 20 * DAY), o.email(b, NOON - 20 * DAY)
        o.email(o.enroll(2), NOON - DAY)
        o.answer(old, a, NOON - 2 * DAY)
        o.answer(old, a, NOON - DAY)  # again the next day: still one lead, on the first day
        o.bounce(bounced, NOON - DAY)
        board = dashboard(session_factory, o)
        assert (board.totals.contacted, board.totals.replies, board.totals.bounces) == (1, 1, 1)
        assert board.totals.reply_rate == board.totals.bounce_rate == 100.0
        assert [d.date for d in board.daily if d.replies] == [date(2026, 12, 24)]

    @pytest.mark.parametrize(
        "query",
        ["period=custom", "period=custom&start_date=2026-02-02&end_date=2026-02-01", "period=all", "period=year",
         "period=custom&start_date=2024-01-01&end_date=2026-01-01", "period=custom&start_date=x&end_date=y"],
    )  # fmt: skip
    def test_a_bad_period_is_refused(self, su, client, query):
        o = Outreach(su, members=1)
        assert client(o).get(f"/api/v1/workspaces/{o.ws}/analytics/dashboard?{query}").status_code == 422


class TestDashboard:
    def test_a_new_workspace_is_all_zeroes(self, su, session_factory):
        o = Outreach(su, members=1)
        board = dashboard(session_factory, o)
        assert board.totals.sent == board.totals.contacted == 0 and board.totals.reply_rate == 0.0
        assert board.attention == [] and board.latest_replies == []
        assert [(c.name, c.last_activity_at) for c in board.campaigns] == [("Outbound", None)]

    def test_everything_that_needs_attention_is_listed_once(self, su, session_factory):
        o = Outreach(su)
        def mailbox(address: str, state: str = "CONNECTED", **sync: Any) -> uuid.UUID:
            box = o.new_mailbox(address)
            o.connect(box, state)
            if sync:
                o.insert("mailbox_sync_states", mailbox_id=box, connection_generation=1, sync_scope="INBOX", **sync)
            return box

        mailbox("fresh@acme.test", status="CURRENT", last_complete_at=NOON - 29 * timedelta(minutes=1))
        stale = mailbox("stale@acme.test", status="LAGGING", last_complete_at=NOON - 31 * timedelta(minutes=1))
        never = mailbox("never@acme.test", status="LAGGING")
        broken = mailbox("expired@acme.test", "RECONNECT_REQUIRED", status="LAGGING", last_complete_at=NOON - DAY)
        no_reading = mailbox("no-imap@acme.test", status="UNAVAILABLE")
        held = mailbox("held@acme.test", status="CURRENT", last_complete_at=NOON)
        o.insert("safety_holds", source_work_identity="t", target_kind="MAILBOX", target_mailbox_id=held, status="ACTIVE", reason="x")

        # 1 of 8 leads bounced (12.5%), one unconfirmed send, one unread real reply.
        enrollments = [o.enroll(i) for i in range(8)]
        messages = [o.email(e, NOON - DAY) for e in enrollments]
        o.bounce(messages[0], NOON - HOUR)
        o.email(enrollments[1], NOON, step=o.w.step2, status="UNKNOWN_OUTCOME")
        o.answer(messages[2], enrollments[2], NOON - HOUR)
        o.answer(messages[3], enrollments[3], NOON - HOUR, kind="AUTOMATED")
        failed = o.new_campaign("Failed")
        o.set("UPDATE public.campaigns SET status='ERROR', previous_status='RUNNING', error_reason='x' WHERE id=%s", failed)
        stuck = o.new_campaign("Stuck")
        o.insert("campaign_planning_jobs", campaign_id=stuck, phase="CAPTURE", state="FAILED", error_reason="Database busy", audience_id=o.w.audience_id)

        board = dashboard(session_factory, o)
        found = {(a.kind.value, a.mailbox_id or a.campaign_id): a for a in board.attention}
        assert len(found) == len(board.attention)
        assert set(found) == {
            ("MAILBOX_NOT_SYNCED", stale), ("MAILBOX_NOT_SYNCED", never), ("MAILBOX_RECONNECT", broken), ("MAILBOX_RECONNECT", no_reading),
            ("MAILBOX_ON_HOLD", held), ("CAMPAIGN_HIGH_BOUNCE", o.campaign), ("UNKNOWN_OUTCOME", o.campaign), ("CAMPAIGN_ERROR", failed),
            ("CAMPAIGN_STUCK_PREPARING", stuck), ("UNREAD_REPLIES", None),
        }  # fmt: skip
        assert found["CAMPAIGN_HIGH_BOUNCE", o.campaign].bounce_rate == 12.5
        assert found["UNREAD_REPLIES", None].count == found["UNKNOWN_OUTCOME", o.campaign].count == 1
        assert {m.email_address: m.status.value for m in board.mailboxes} == {
            "fresh@acme.test": "CONNECTED", "stale@acme.test": "CONNECTED", "never@acme.test": "CONNECTED", "expired@acme.test": "RECONNECT",
            "no-imap@acme.test": "CONNECTED", "held@acme.test": "ON_HOLD", "sender@acme.test": "DISCONNECTED",
        }  # fmt: skip

    def test_it_works_before_migration_0060(self, su, session_factory):
        o = Outreach(su, members=1)
        o.connect(o.mailbox)
        o.insert("mailbox_sync_states", mailbox_id=o.mailbox, connection_generation=1, sync_scope="INBOX", status="LAGGING", last_complete_at=NOON - DAY)
        columns = "(workspace_id, mailbox_id, sync_scope, status, last_complete_at, failure_count)"
        su.execute(f"REVOKE SELECT {columns} ON public.mailbox_sync_states FROM app_api")
        try:
            board = dashboard(session_factory, o)
        finally:
            su.execute(f"GRANT SELECT {columns} ON public.mailbox_sync_states TO app_api")
        assert board.sync_times_available is False and board.attention == []
        assert dashboard(session_factory, o).mailboxes[0].last_sync_at == NOON - DAY

    def test_the_daily_limit_and_latest_replies(self, su, session_factory):
        o = Outreach(su)
        o.insert("tenant_rate_policies", mailbox_id=o.mailbox, kind="MAILBOX", unit="MESSAGE", limit_value=40, window_seconds=86400, window_kind="ROLLING")
        for i in range(7):
            enrollment = o.enroll(i)
            message = o.email(enrollment, NOON - DAY)
            talk = o.answer(message, enrollment, NOON - (20 - i) * HOUR, text=f"  Reply {i} ")
        o.answer(message, enrollment, NOON - HOUR, conversation=talk, text="Newest")
        o.answer(message, enrollment, NOON - HOUR / 2, conversation=talk, kind="OUT_OF_OFFICE", text="Away")
        board = dashboard(session_factory, o)
        assert board.mailboxes[0].daily_limit == 40
        assert [r.snippet for r in board.latest_replies] == ["Newest", "Reply 5", "Reply 4", "Reply 3", "Reply 2"]
        assert board.latest_replies[0].conversation_id == talk and board.latest_replies[0].sender_name == "Lee"

    def test_archived_campaigns_and_drafts_only_with_numbers(self, su, session_factory):
        o = Outreach(su)
        o.set("UPDATE public.campaigns SET status='ARCHIVED', previous_status='PAUSED', archived_at=now() WHERE id=%s", o.campaign)
        o.insert("campaigns", name="Draft", creator_id=o.w.owner)
        assert dashboard(session_factory, o).campaigns == []
        enrollment = o.enroll(0)
        o.bounce(o.email(enrollment, NOON - HOUR), NOON)
        board = dashboard(session_factory, o)
        assert [c.status for c in board.campaigns] == ["ARCHIVED"]
        assert board.attention == []  # nothing to do about an archived campaign's rate


class TestInboxTabs:
    def test_the_default_is_real_replies_and_filters_combine(self, su, session_factory):
        o = busy_week(su, NOON)
        assert len(inbox(session_factory, o).items) == 2
        page = inbox(session_factory, o, InboxTab.AUTO, search_query="private@else.test")
        assert page.items == [] and page.tab_counts[InboxTab.REPLIES].conversations == 1
        assert page.tab_counts[InboxTab.AUTO].conversations == 0
        archived = inbox(session_factory, o, filter_mode=ConversationFilter.ARCHIVED)
        assert archived.items == [] and archived.tab_counts[InboxTab.ALL].conversations == 0

    def test_paging_a_tab_returns_each_conversation_once(self, su, session_factory):
        o = Outreach(su)
        for i in range(8):
            enrollment = o.enroll(i)
            o.answer(o.email(enrollment, NOON - DAY), enrollment, NOON - i * HOUR, kind="AUTOMATED" if i % 2 else "HUMAN_REPLY")
        seen, cursor = [], None
        while True:
            page = inbox(session_factory, o, limit=3, cursor=cursor)
            seen += [c.id for c in page.items]
            assert page.tab_counts[InboxTab.REPLIES].conversations == 4  # not of the page
            cursor = page.next_cursor
            if not cursor:
                break
        assert len(seen) == len(set(seen)) == 4

    def test_the_badge_counts_unread_real_replies_only(self, su, session_factory):
        o = Outreach(su)
        a, b = o.enroll(0), o.enroll(1)
        first, second = o.email(a, NOON - DAY), o.email(b, NOON - DAY)
        o.answer(second, b, NOON - 5 * HOUR, kind="OUT_OF_OFFICE")
        assert inbox(session_factory, o, InboxTab.ALL).unread_count == 0
        talk = o.answer(first, a, NOON - 5 * HOUR)
        unread = dict(filter_mode=ConversationFilter.UNREAD)
        assert inbox(session_factory, o).unread_count == len(inbox(session_factory, o, **unread).items) == 1

        o.set("UPDATE public.conversations SET read_at=%s WHERE id=%s", NOON - 4 * HOUR, talk)
        o.answer(first, a, NOON - 3 * HOUR, kind="AUTOMATED", conversation=talk)
        o.set("UPDATE public.conversations SET latest_activity_at=%s WHERE id=%s", NOON - 3 * HOUR, talk)
        page = inbox(session_factory, o, **unread)
        assert page.unread_count == 0 and page.items == []  # the auto-reply did not reopen it
        o.answer(first, a, NOON - HOUR, conversation=talk)
        page = inbox(session_factory, o, **unread)
        assert page.unread_count == len(page.items) == 1
        assert AttentionKind.UNREAD_REPLIES in kinds(dashboard(session_factory, o))
        o.set("UPDATE public.conversations SET archived_at=now() WHERE id=%s", talk)
        assert inbox(session_factory, o).unread_count == 0
