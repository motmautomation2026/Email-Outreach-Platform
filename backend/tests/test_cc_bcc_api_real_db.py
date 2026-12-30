"""I-96 (ADR-0027 D2, D5, D7, D11-D13): CC/BCC through the API services against
a REAL PostgreSQL, as app_api: validation and warnings on save, paused-only
campaign edits, step overrides, duplication, preview, preflight, the inbox and
planning pacing. No email is sent.
"""
# ruff: noqa: E402, E501, F811 -- imports follow importorskip; long lines are SQL; fixtures.
from __future__ import annotations

import pytest

pytest.importorskip("pgserver")
psycopg = pytest.importorskip("psycopg")

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.config import Settings
from app.core.errors import AppError
from app.modules.campaigns.pacing import MailboxPacing, pacing_from_policies
from app.modules.campaigns.preflight import PreflightService
from app.modules.campaigns.schemas import (
    CampaignDuplicateIn,
    CampaignUpdateIn,
    CopiesPreviewIn,
    SequenceStepCreateIn,
    SequenceStepUpdateIn,
)
from app.modules.campaigns.sequence_service import SequenceService
from app.modules.campaigns.service import CampaignService
from app.modules.campaigns.worker_repository import CampaignWorkerRepository
from app.modules.inbox.repository import InboxRepository
from tests.support.pause_support import api, world
from tests.support.real_pg import throwaway_database
from tests.support.real_seed import seed_world

pytestmark = pytest.mark.filterwarnings("ignore")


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


def draft(su):
    w = seed_world(su, running=False, campaign_type="STANDARD", enroll_first=False, config={})
    su.execute(
        "INSERT INTO public.campaign_mailboxes (workspace_id, campaign_id, mailbox_id) VALUES (%s,%s,%s)",
        [w.ws, w.campaign_id, w.mailbox_id],
    )
    return w


def version(su, w) -> int:
    return su.execute("SELECT version FROM public.campaigns WHERE id=%s", [w.campaign_id]).fetchone()[0]


def update(session_factory, su, w, **fields):
    session, ctx = api(session_factory, w)
    try:
        out = CampaignService(session).update_campaign(
            ctx, w.campaign_id, CampaignUpdateIn(expected_version=version(su, w), **fields)
        )
        session.commit()
        return out
    finally:
        session.close()


def call(session_factory, w, fn, role: str = "MANAGER"):
    session, ctx = api(session_factory, w, role)
    try:
        out = fn(session, ctx)
        session.commit()
        return out
    finally:
        session.close()


def step_version(su, step_id) -> int:
    return su.execute("SELECT version FROM public.sequence_steps WHERE id=%s", [step_id]).fetchone()[0]


class TestCampaignCopies:
    def test_saved_returned_and_a_lead_in_the_audience_is_a_warning(self, session_factory, su):
        w = draft(su)
        out = update(
            session_factory, su, w,
            email_cc=[" Boss@Client.test ", "{{custom.assistant_email}}"],
            email_bcc=["lead1@target1.test"],
        )
        assert out.email_cc == ["Boss@Client.test", "{{custom.assistant_email}}"]
        assert out.email_bcc == ["lead1@target1.test"]
        assert out.stop_on_participant_reply is True
        assert len(out.cc_warnings) == 1 and "lead1@target1.test" in out.cc_warnings[0]
        assert su.execute("SELECT email_cc FROM public.campaigns WHERE id=%s", [w.campaign_id]).fetchone()[0] == [
            "Boss@Client.test",
            "{{custom.assistant_email}}",
        ]

    @pytest.mark.parametrize(
        "fields",
        [
            {"email_cc": ["{{custom.unknown thing}}"]},
            {"email_cc": ["{{nope}}"]},
            {"email_cc": ["{{first_name}}@acme.test"]},
            {"email_cc": ["sender@acme.test"]},  # the campaign's own mailbox
            {"email_cc": ["a@x.test"], "email_bcc": ["A@x.test"]},
            {"email_bcc": ["bad\r\nBcc: evil@x.test"]},
        ],
    )
    def test_invalid_configurations_are_refused(self, session_factory, su, fields):
        w = draft(su)
        with pytest.raises(AppError) as exc:
            update(session_factory, su, w, **fields)
        assert exc.value.status_code == 422
        assert su.execute("SELECT email_cc, email_bcc FROM public.campaigns WHERE id=%s", [w.campaign_id]).fetchone() == ([], [])

    def test_more_than_five_is_refused_by_the_schema(self):
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            CampaignUpdateIn(expected_version=1, email_cc=[f"a{i}@x.test" for i in range(6)])

    def test_running_refused_paused_allowed(self, session_factory, su):
        w = world(su)  # RUNNING, activated
        with pytest.raises(AppError) as exc:
            update(session_factory, su, w, email_cc=["boss@client.test"])
        assert exc.value.status_code == 409
        su.execute("UPDATE public.campaigns SET status='PAUSED', paused_at=now() WHERE id=%s", [w.campaign_id])
        out = update(session_factory, su, w, email_cc=["boss@client.test"], stop_on_participant_reply=False)
        assert out.email_cc == ["boss@client.test"] and out.stop_on_participant_reply is False

    def test_a_name_only_edit_leaves_copies_alone(self, session_factory, su):
        w = draft(su)
        update(session_factory, su, w, email_cc=["boss@client.test"])
        out = update(session_factory, su, w, name="Renamed")
        assert out.email_cc == ["boss@client.test"]


class TestStepCopies:
    def test_override_saved_validated_and_counted(self, session_factory, su):
        w = draft(su)
        update(session_factory, su, w, email_cc=["boss@client.test"], email_bcc=["audit@client.test"])
        step = call(
            session_factory, w,
            lambda s, c: SequenceService(s).update_step(
                c, w.campaign_id, w.step2,
                SequenceStepUpdateIn(
                    expected_version=step_version(su, w.step2),
                    email_cc_mode="REPLACE",
                    email_cc=["a@client.test", "b@client.test", "{{custom.cfo}}"],
                    email_bcc=["c@client.test"],
                ),
            ),
        )
        assert (step.email_cc_mode, step.email_cc, step.email_bcc) == (
            "REPLACE", ["a@client.test", "b@client.test", "{{custom.cfo}}"], ["c@client.test"],
        )
        seq = call(session_factory, w, lambda s, c: SequenceService(s).get_sequence(c, w.campaign_id))
        assert seq.max_recipients_per_email == 5  # 1 + 3 CC + 1 BCC on step 2

        with pytest.raises(AppError) as exc:
            call(
                session_factory, w,
                lambda s, c: SequenceService(s).update_step(
                    c, w.campaign_id, w.step2,
                    SequenceStepUpdateIn(expected_version=step_version(su, w.step2), email_cc=["{{bogus}}"]),
                ),
            )
        assert exc.value.status_code == 422

    def test_a_new_step_and_a_wait_step(self, session_factory, su):
        w = draft(su)
        step = call(
            session_factory, w,
            lambda s, c: SequenceService(s).add_step(
                c, w.campaign_id,
                SequenceStepCreateIn(
                    kind="EMAIL", position=4, email_subject="Hi", email_body_html="<p>x</p>",
                    leading_wait_minutes=60, email_cc_mode="NONE",
                ),
            ),
        )
        assert step.email_cc_mode == "NONE"
        with pytest.raises(AppError):
            call(
                session_factory, w,
                lambda s, c: SequenceService(s).add_step(
                    c, w.campaign_id,
                    SequenceStepCreateIn(kind="WAIT", position=9, wait_duration_minutes=60, email_cc=["a@x.test"]),
                ),
            )

    def test_duplicates_copy_the_configuration(self, session_factory, su):
        w = draft(su)
        update(session_factory, su, w, email_cc=["boss@client.test"], stop_on_participant_reply=False)
        call(
            session_factory, w,
            lambda s, c: SequenceService(s).update_step(
                c, w.campaign_id, w.step1,
                SequenceStepUpdateIn(
                    expected_version=step_version(su, w.step1), email_cc_mode="REPLACE", email_cc=["x@client.test"]
                ),
            ),
        )
        seq = call(session_factory, w, lambda s, c: SequenceService(s).duplicate_step(c, w.campaign_id, w.step1))
        copies = [s for s in seq.steps if s.kind == "EMAIL" and s.email_cc == ["x@client.test"]]
        assert len(copies) == 2 and all(s.email_cc_mode == "REPLACE" for s in copies)

        dup = call(session_factory, w, lambda s, c: CampaignService(s).duplicate_campaign(c, w.campaign_id, CampaignDuplicateIn()))
        assert dup.email_cc == ["boss@client.test"] and dup.stop_on_participant_reply is False
        modes = su.execute(
            "SELECT email_cc_mode, email_cc FROM public.sequence_steps WHERE campaign_id=%s AND kind='EMAIL' ORDER BY position",
            [dup.id],
        ).fetchall()
        assert ("REPLACE", ["x@client.test"]) in modes


class TestPreviewAndPreflight:
    def test_preview_resolves_for_the_lead_and_says_what_was_dropped(self, session_factory, su):
        w = draft(su)
        member = su.execute(
            "SELECT id FROM public.campaign_audience_members WHERE audience_id=%s ORDER BY capture_ordinal LIMIT 1",
            [w.audience_id],
        ).fetchone()[0]
        out = call(
            session_factory, w,
            lambda s, c: SequenceService(s).preview_copies(
                c, w.campaign_id, w.step1,
                CopiesPreviewIn(
                    audience_member_id=member,
                    email_cc_mode="REPLACE",
                    email_cc=["boss@client.test", "{{custom.missing}}", "sender@acme.test"],
                    email_bcc=["{{email}}"],
                ),
            ),
        )
        assert out.cc == ["boss@client.test"] and out.bcc == []
        assert sorted((d.field, d.reason) for d in out.dropped) == [
            ("bcc", "is_recipient"), ("cc", "empty"), ("cc", "is_sender"),
        ]
        assert out.recipient_count == 2

    def test_gmail_bcc_is_refused_when_the_switch_is_off(self, session_factory, su, monkeypatch):
        w = draft(su)
        su.execute("SET session_replication_role = replica")
        su.execute("UPDATE public.mailboxes SET provider='GMAIL' WHERE id=%s", [w.mailbox_id])
        su.execute("SET session_replication_role = origin")
        update(session_factory, su, w, email_bcc=["audit@client.test"])
        monkeypatch.setattr("app.modules.campaigns.preflight.unsubscribe_ready", lambda s: True)

        result = call(session_factory, w, lambda s, c: PreflightService(s).run(c, w.campaign_id))
        assert "copies_gmail_bcc_refused" not in {e.code for e in result.errors}

        monkeypatch.setattr(Settings.current(), "gmail_bcc_allowed", False)
        result = call(session_factory, w, lambda s, c: PreflightService(s).run(c, w.campaign_id))
        assert "copies_gmail_bcc_refused" in {e.code for e in result.errors}

    def test_a_mailbox_added_later_that_is_copied_fails_preflight(self, session_factory, su, monkeypatch):
        w = draft(su)
        update(session_factory, su, w, email_cc=["other@acme.test"])
        su.execute("SET session_replication_role = replica")
        su.execute("UPDATE public.mailboxes SET original_address='other@acme.test' WHERE id=%s", [w.mailbox_id])
        su.execute("SET session_replication_role = origin")
        monkeypatch.setattr("app.modules.campaigns.preflight.unsubscribe_ready", lambda s: True)
        result = call(session_factory, w, lambda s, c: PreflightService(s).run(c, w.campaign_id))
        assert "copies_invalid" in {e.code for e in result.errors}

    def test_a_mailbox_limit_below_the_recipients_per_email_fails_preflight(self, session_factory, su, monkeypatch):
        # 1 + 2 CC + 1 BCC = 4 recipients; a limit of 3 could never send one.
        w = draft(su)
        update(session_factory, su, w, email_cc=["a@client.test", "b@client.test"], email_bcc=["c@client.test"])
        su.execute(
            "INSERT INTO public.tenant_rate_policies (workspace_id, mailbox_id, kind, unit, window_seconds, limit_value, window_kind, min_spacing_seconds) "
            "VALUES (%s,%s,'MAILBOX','MESSAGE',86400,3,'ROLLING',0)",
            [w.ws, w.mailbox_id],
        )
        monkeypatch.setattr("app.modules.campaigns.preflight.unsubscribe_ready", lambda s: True)
        run = lambda s, c: PreflightService(s).run(c, w.campaign_id)  # noqa: E731
        assert "copies_exceed_mailbox_limit" in {e.code for e in call(session_factory, w, run).errors}

        su.execute("UPDATE public.tenant_rate_policies SET limit_value=4 WHERE mailbox_id=%s", [w.mailbox_id])
        assert "copies_exceed_mailbox_limit" not in {e.code for e in call(session_factory, w, run).errors}

    def test_no_copies_no_new_issues(self, session_factory, su, monkeypatch):
        w = draft(su)
        monkeypatch.setattr("app.modules.campaigns.preflight.unsubscribe_ready", lambda s: True)
        result = call(session_factory, w, lambda s, c: PreflightService(s).run(c, w.campaign_id))
        assert not [i for i in (*result.errors, *result.warnings) if i.code.startswith("copies_")]


class TestInboxAndPacing:
    def test_the_conversation_shows_the_outbound_cc(self, session_factory, su):
        from tests.test_tracking_real_db import (
            connect_mailbox,
            page,
            reply_message,
            run_sync,
            seed_sent_world,
        )

        w = seed_sent_world(su)
        connect_mailbox(su, w)
        su.execute("SET session_replication_role = replica")
        su.execute("UPDATE public.messages SET cc_addresses=%s, bcc_addresses=%s WHERE id=%s", [["boss@client.test"], ["audit@client.test"], w.message1_id])
        su.execute("SET session_replication_role = origin")
        run_sync(session_factory, w, [page(reply_message("in-1"))])
        conversation = su.execute("SELECT conversation_id FROM public.inbound_messages WHERE mailbox_id=%s", [w.mailbox_id]).fetchone()[0]

        detail = call(session_factory, w, lambda s, c: InboxRepository(s).get_conversation(w.ws, conversation), role="OWNER")
        outbound = [m for m in detail.messages if m.direction.value == "OUTBOUND"]
        assert outbound and outbound[0].cc_emails == ["boss@client.test"]
        # BCC is never shown in the thread.
        assert all("audit@client.test" not in (m.cc_emails or []) for m in detail.messages)

    def test_pacing_divides_the_mailbox_cap_by_recipients(self, session_factory, su):
        policies = [{"window_kind": "CALENDAR_DAY", "window_seconds": 86400, "limit_value": 50, "min_spacing_seconds": 0}]
        default = MailboxPacing(50, 0)
        assert pacing_from_policies(policies, default).daily_cap == 50
        assert pacing_from_policies(policies, default, recipients=3).daily_cap == 16

        w = draft(su)
        update(session_factory, su, w, email_cc=["a@client.test", "{{custom.b}}"])
        session = session_factory()
        try:
            from app.db.context import enter_worker_scope

            enter_worker_scope(session, workspace_id=w.ws, role_name="app_worker_general")
            assert CampaignWorkerRepository(session).max_recipients_per_email(
                workspace_id=w.ws, campaign_id=w.campaign_id
            ) == 3
        finally:
            session.close()


# --- Review follow-ups F3/F4: limits and CC/BCC re-checked for activated campaigns ---


def set_mailbox_cap(su, w, cap: int) -> None:
    su.execute("DELETE FROM public.tenant_rate_policies WHERE mailbox_id=%s AND kind='MAILBOX'", [w.mailbox_id])
    su.execute(
        "INSERT INTO public.tenant_rate_policies (workspace_id, mailbox_id, kind, unit, window_seconds, limit_value, window_kind, min_spacing_seconds) "
        "VALUES (%s,%s,'MAILBOX','MESSAGE',86400,%s,'ROLLING',0)",
        [w.ws, w.mailbox_id, cap],
    )


def paused_with(session_factory, su, **copies):
    w = world(su, status="PAUSED")
    su.execute("UPDATE public.campaigns SET paused_at=now() WHERE id=%s", [w.campaign_id])
    update(session_factory, su, w, **copies)
    return w


def resume_codes(session_factory, w) -> set[str]:
    from app.modules.campaigns.repository import CampaignRepository

    def run(s, c):
        row = CampaignRepository(s).get_campaign(workspace_id=c.workspace_id, campaign_id=w.campaign_id)
        return PreflightService(s).run_for_resume(c, row)

    result = call(session_factory, w, run)
    return {e.code for e in result.errors}


def set_limit(session_factory, w, cap: int):
    from app.modules.rate_limit.policy_service import (
        MailboxLimitsIn,
        MailboxLimitsService,
    )

    return call(
        session_factory, w,
        lambda s, c: MailboxLimitsService(s).set(c, w.mailbox_id, MailboxLimitsIn(daily_cap=cap, min_spacing_seconds=0)),
    )


class TestResumeRechecksCopies:
    def test_gmail_bcc_added_while_paused_fails_resume(self, session_factory, su, monkeypatch):
        w = paused_with(session_factory, su, email_bcc=["audit@client.test"])
        su.execute("SET session_replication_role = replica")
        su.execute("UPDATE public.mailboxes SET provider='GMAIL' WHERE id=%s", [w.mailbox_id])
        su.execute("SET session_replication_role = origin")
        monkeypatch.setattr("app.modules.campaigns.preflight.unsubscribe_ready", lambda s: True)
        assert "copies_gmail_bcc_refused" not in resume_codes(session_factory, w)
        monkeypatch.setattr(Settings.current(), "gmail_bcc_allowed", False)
        assert "copies_gmail_bcc_refused" in resume_codes(session_factory, w)

    def test_a_copied_mailbox_fails_resume(self, session_factory, su, monkeypatch):
        w = paused_with(session_factory, su, email_cc=["other@acme.test"])
        su.execute("SET session_replication_role = replica")
        su.execute("UPDATE public.mailboxes SET original_address='other@acme.test' WHERE id=%s", [w.mailbox_id])
        su.execute("SET session_replication_role = origin")
        monkeypatch.setattr("app.modules.campaigns.preflight.unsubscribe_ready", lambda s: True)
        assert "copies_invalid" in resume_codes(session_factory, w)

    def test_cc_added_while_paused_above_the_limit_fails_resume(self, session_factory, su, monkeypatch):
        w = paused_with(session_factory, su, email_cc=["a@client.test", "b@client.test"])
        set_mailbox_cap(su, w, 2)
        monkeypatch.setattr("app.modules.campaigns.preflight.unsubscribe_ready", lambda s: True)
        assert "copies_exceed_mailbox_limit" in resume_codes(session_factory, w)
        set_mailbox_cap(su, w, 3)
        assert "copies_exceed_mailbox_limit" not in resume_codes(session_factory, w)


class TestLoweringAMailboxLimit:
    @pytest.mark.parametrize("status", ["PAUSED", "RUNNING"])
    def test_refused_below_an_activated_campaigns_recipients(self, session_factory, su, status):
        w = paused_with(session_factory, su, email_cc=["a@client.test", "b@client.test"])  # 3 recipients
        if status == "RUNNING":
            su.execute("UPDATE public.campaigns SET status='RUNNING', paused_at=NULL WHERE id=%s", [w.campaign_id])
        set_mailbox_cap(su, w, 50)
        name = su.execute("SELECT name FROM public.campaigns WHERE id=%s", [w.campaign_id]).fetchone()[0]

        with pytest.raises(AppError) as exc:
            set_limit(session_factory, w, 2)
        assert exc.value.status_code == 409 and name in exc.value.message
        cap = su.execute("SELECT limit_value FROM public.tenant_rate_policies WHERE mailbox_id=%s AND kind='MAILBOX'", [w.mailbox_id]).fetchone()[0]
        assert cap == 50  # nothing saved

        assert set_limit(session_factory, w, 3).daily_cap == 3

    def test_no_copies_or_a_draft_never_blocks(self, session_factory, su):
        w = world(su)  # RUNNING, no CC/BCC
        set_mailbox_cap(su, w, 50)
        assert set_limit(session_factory, w, 1).daily_cap == 1

        d = draft(su)  # drafts are checked by preflight at activation
        update(session_factory, su, d, email_cc=["a@client.test", "b@client.test"])
        set_mailbox_cap(su, d, 50)
        assert set_limit(session_factory, d, 1).daily_cap == 1
