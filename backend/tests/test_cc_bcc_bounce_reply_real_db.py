"""I-96 (ADR-0027 D9/D10): bounces and replies on CC'd emails, against a REAL
PostgreSQL through the reply-sync path (mailbox DSNs and replies), as the real
roles. A CC/BCC bounce never bounces the lead; a bounce that names nobody on a
CC'd email stops only the lead's sequence; a CC participant's reply threads.
"""

# ruff: noqa: E402, E501, F811 -- imports follow importorskip; long lines are SQL; fixtures.
from __future__ import annotations

from dataclasses import replace

import pytest

pytest.importorskip("pgserver")
pytest.importorskip("psycopg")

from app.modules.analytics.repository import AnalyticsRepository
from tests.test_tracking_real_db import (  # noqa: F401 -- fixtures
    as_api,
    connect_mailbox,
    dsn_message,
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

CC = "Boss@Client.test"
BCC = "audit@client.test"


def cc_world(su, *, stop_on_participant_reply: bool = True):
    w = seed_sent_world(su)
    connect_mailbox(su, w)
    su.execute("SET session_replication_role = replica")
    su.execute(
        "UPDATE public.messages SET cc_addresses=%s, bcc_addresses=%s WHERE id=%s",
        [[CC], [BCC], w.message1_id],
    )
    su.execute(
        "UPDATE public.campaigns SET stop_on_participant_reply=%s WHERE id=%s",
        [stop_on_participant_reply, w.campaign_id],
    )
    su.execute("SET session_replication_role = origin")
    return w


def dsn_for(
    provider_id: str,
    recipient: str | None,
    *,
    status: str = "5.1.1",
    action: str = "failed",
):
    msg = dsn_message(provider_id, status=status, action=action)
    report = msg.report_text or ""
    if recipient is None:
        report = report.replace("Final-Recipient: rfc822; lead0@target0.test\n", "")
    else:
        report = report.replace("lead0@target0.test", recipient)
    return replace(msg, report_text=report)


def lead_state(su, w):
    return su.execute(
        "SELECT state, stop_reason FROM public.campaign_enrollments WHERE id=%s",
        [w.enrollment_id],
    ).fetchone()


def bounce_rows(su, w) -> int:
    return scalar(
        su,
        "SELECT count(*) FROM public.message_events WHERE message_id=%s AND kind='BOUNCED'",
        [w.message1_id],
    )


class TestParticipantBounces:
    def test_a_cc_hard_bounce_suppresses_the_cc_address_and_never_the_lead(
        self, session_factory, su
    ):
        w = cc_world(su)
        result, _ = run_sync(
            session_factory, w, [page(dsn_for("dsn-cc", "boss@client.test"))]
        )
        assert result.status == "CURRENT", result.error

        assert lead_state(su, w) == ("ACTIVE", None)
        assert (
            su.execute(
                "SELECT status FROM public.messages WHERE id=%s", [w.follow_up_id]
            ).fetchone()[0]
            == "PLANNED"
        )
        assert (
            bounce_rows(su, w) == 0
        )  # not the lead's bounce: no stats, no auto-hold rate
        assert (
            scalar(
                su,
                "SELECT count(*) FROM public.recipient_outcomes WHERE enrollment_id=%s",
                [w.enrollment_id],
            )
            == 0
        )
        suppressed = su.execute(
            """SELECT ra.canonical_address, src.evidence->>'role', src.evidence->>'message_id'
               FROM public.suppressions s JOIN public.recipient_addresses ra ON ra.id = s.address_id
               JOIN public.suppression_sources src ON src.suppression_id = s.id
               WHERE s.workspace_id=%s AND s.reason='HARD_BOUNCE' AND s.status='ACTIVE'""",
            [w.ws],
        ).fetchall()
        assert suppressed == [("boss@client.test", "CC", str(w.message1_id))]
        assert (
            scalar(
                su,
                "SELECT count(*) FROM public.domain_events WHERE workspace_id=%s AND event_type='recipient.participant_bounced'",
                [w.ws],
            )
            == 1
        )

    def test_a_bcc_soft_bounce_changes_nothing(self, session_factory, su):
        w = cc_world(su)
        run_sync(
            session_factory,
            w,
            [page(dsn_for("dsn-bcc", BCC, status="4.2.2", action="delayed"))],
        )
        assert lead_state(su, w) == ("ACTIVE", None)
        assert bounce_rows(su, w) == 0
        assert (
            scalar(
                su,
                "SELECT count(*) FROM public.suppressions WHERE workspace_id=%s",
                [w.ws],
            )
            == 0
        )

    def test_the_leads_own_bounce_on_a_cced_email_still_bounces_the_lead(
        self, session_factory, su
    ):
        w = cc_world(su)
        run_sync(session_factory, w, [page(dsn_for("dsn-lead", "lead0@target0.test"))])
        assert lead_state(su, w) == ("STOPPED", "HARD_BOUNCE")
        assert bounce_rows(su, w) == 1

    def test_a_bounce_naming_nobody_stops_only_the_leads_sequence(
        self, session_factory, su
    ):
        w = cc_world(su)
        run_sync(session_factory, w, [page(dsn_for("dsn-none", None))])
        assert lead_state(su, w) == ("STOPPED", "BOUNCE_RECIPIENT_UNCLEAR")
        assert su.execute(
            "SELECT status, terminal_reason FROM public.messages WHERE id=%s",
            [w.follow_up_id],
        ).fetchone() == ("CANCELLED", "bounce_recipient_unclear")
        assert bounce_rows(su, w) == 0
        assert (
            scalar(
                su,
                "SELECT count(*) FROM public.suppressions WHERE workspace_id=%s",
                [w.ws],
            )
            == 0
        )
        assert (
            scalar(
                su,
                "SELECT count(*) FROM public.recipient_outcomes WHERE enrollment_id=%s",
                [w.enrollment_id],
            )
            == 0
        )
        with session_factory() as session:
            as_api(session, w)
            assert (
                AnalyticsRepository(session).get_campaign_analytics(
                    w.ws, w.campaign_id
                )["bounced"]
                == 0
            )
        # The leads sheet flags it for review; the lead is not counted as bounced.
        from app.modules.campaigns.leads_sheet import CampaignLeadsSheetService
        from tests.support.pause_support import api

        session, ctx = api(session_factory, w, "OWNER")
        try:
            sheet = CampaignLeadsSheetService(session).get_sheet(
                ctx, w.campaign_id, view="all"
            )
        finally:
            session.rollback()
            session.close()
        flagged = [r for r in sheet.rows if r.bounce_recipient_unclear]
        assert len(flagged) == 1 and flagged[0].status != "BOUNCED"

    def test_a_mailbox_dsn_naming_a_stranger_cannot_suppress_anyone(
        self, session_factory, su
    ):
        w = cc_world(su)
        run_sync(
            session_factory, w, [page(dsn_for("dsn-forged", "victim@elsewhere.test"))]
        )
        assert (
            scalar(
                su,
                "SELECT count(*) FROM public.suppressions WHERE workspace_id=%s",
                [w.ws],
            )
            == 0
        )
        assert lead_state(su, w) == ("STOPPED", "BOUNCE_RECIPIENT_UNCLEAR")

    def test_without_cc_a_bounce_naming_nobody_behaves_as_before(
        self, session_factory, su
    ):
        w = seed_sent_world(su)
        connect_mailbox(su, w)
        run_sync(session_factory, w, [page(dsn_for("dsn-plain", None))])
        assert lead_state(su, w) == ("STOPPED", "HARD_BOUNCE")
        assert bounce_rows(su, w) == 1


class TestParticipantReplies:
    def test_a_reply_from_the_cc_threads_into_the_conversation_and_stops(
        self, session_factory, su
    ):
        w = cc_world(su)
        result, _ = run_sync(
            session_factory,
            w,
            [page(reply_message("in-cc", sender="boss@client.test"))],
        )
        assert result.status == "CURRENT", result.error
        assert result.replies_matched == 1
        link = su.execute(
            "SELECT outbound_message_id, enrollment_id, status FROM public.inbound_outreach_links WHERE workspace_id=%s",
            [w.ws],
        ).fetchall()
        assert link == [(w.message1_id, w.enrollment_id, "CONFIRMED")]
        assert lead_state(su, w) == ("STOPPED", "REPLIED")

    def test_with_the_setting_off_a_participant_reply_is_linked_but_does_not_stop(
        self, session_factory, su
    ):
        w = cc_world(su, stop_on_participant_reply=False)
        result, _ = run_sync(
            session_factory, w, [page(reply_message("in-cc2", sender=BCC))]
        )
        assert result.replies_matched == 1
        assert lead_state(su, w) == ("ACTIVE", None)
        assert (
            scalar(
                su,
                "SELECT count(*) FROM public.recipient_outcomes WHERE kind='REPLIED' AND enrollment_id=%s",
                [w.enrollment_id],
            )
            == 0
        )

    def test_with_the_setting_off_the_leads_own_reply_still_stops(
        self, session_factory, su
    ):
        w = cc_world(su, stop_on_participant_reply=False)
        run_sync(session_factory, w, [page(reply_message("in-lead"))])
        assert lead_state(su, w) == ("STOPPED", "REPLIED")

    def test_someone_who_was_not_copied_follows_the_participant_setting(
        self, session_factory, su
    ):
        """I-109: they quote our Message-ID, so the reply is linked."""
        w = cc_world(su, stop_on_participant_reply=False)
        result, _ = run_sync(
            session_factory,
            w,
            [page(reply_message("in-x", sender="other@client.test"))],
        )
        assert result.replies_matched == 1
        assert lead_state(su, w) == ("ACTIVE", None)
