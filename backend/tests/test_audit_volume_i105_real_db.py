"""I-105 on a REAL PostgreSQL (pgserver): periodic work writes no audit rows for no-ops.

* A message nothing can reconcile is audited once and then left alone; one the
  provider can look up is re-checked with a growing delay, then no longer.
* A message deferred again and again is audited once per reason and day.
* The scheduler can see (and logs) an audit action that is flooding (0059).
* The clean-up script removes the existing flood and nothing else.

No provider is called and no email is sent."""

# ruff: noqa: E402, E501, F811
from __future__ import annotations

import importlib.util
import json
import logging
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("pgserver")
psycopg = pytest.importorskip("psycopg")

from app.core.audit_volume import find_noisy_audit_actions, log_noisy_audit_actions
from app.modules.mailboxes.providers.base import ProviderCapability, ProviderSendResult
from app.modules.rate_limit.schemas import RateLimitUnavailable
from app.modules.sending.reconciliation_service import (
    MAX_LOOKUPS,
    ReconciliationService,
)
from app.modules.sending.repository import SendingRepository
from tests.support.pause_support import add_message, world
from tests.support.real_pg import MIGRATOR, as_user, throwaway_database
from tests.test_i90_apply_real_db import recover_all, unknown
from tests.test_late_provider_result_real_db import (  # noqa: F401
    session_factory,
    su,
    uri,
)
from tests.test_same_thread_real_db import replica
from tests.test_send_deferral_real_db import claimed_message, execute

_PATH = Path(__file__).resolve().parents[1] / "scripts" / "i105_audit_cleanup.py"
_spec = importlib.util.spec_from_file_location("i105_cleanup", _PATH)
assert _spec and _spec.loader
cleanup = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = cleanup
_spec.loader.exec_module(cleanup)

UNSUPPORTED = "message.reconciliation_unsupported"
CHECKED = "message.reconciliation_checked"
NOW = datetime.now(UTC)


def unknown_message(su, session_factory, *, provider: str, rfc: str | None = "<m@acme.test>"):
    """A message left UNKNOWN_OUTCOME by the recovery sweep, as in production."""
    w = world(su, members=1)
    replica(su, "UPDATE public.mailboxes SET provider=%s WHERE id=%s", [provider, w.mailbox_id])
    message, attempt = unknown(su, w, 0)
    replica(su, "UPDATE public.messages SET rfc_message_id=%s WHERE id=%s", [rfc and f"{uuid.uuid4()}{rfc}", message])
    recover_all(session_factory, w)
    return w, message, attempt


def audits(su, message, action: str) -> int:
    return su.execute(
        "SELECT count(*) FROM public.audit_events WHERE target_id=%s AND action=%s", [message, action]
    ).fetchone()[0]


def meta(su, attempt) -> dict:
    return su.execute(
        "SELECT reconciliation_metadata FROM public.message_attempts WHERE id=%s", [attempt]
    ).fetchone()[0]


def set_meta(su, attempt, value: dict) -> None:
    replica(su, "UPDATE public.message_attempts SET reconciliation_metadata=%s WHERE id=%s", [json.dumps(value), attempt])


def gmail(result=None) -> MagicMock:
    provider = MagicMock()
    provider.capabilities = frozenset({ProviderCapability.LOOKUP_MESSAGE})
    provider.lookup_message.return_value = result
    return provider


CONNECTION = {"credential_ciphertext": b"c", "nonce": b"n", "encryption_key_id": "k", "protected_config": None}


def reconcile(session_factory, w, now, provider=None, connection=CONNECTION) -> dict[str, int]:
    session = session_factory()
    try:
        if provider is None:  # the real adapter registry: what production decides
            return ReconciliationService(session).reconcile_unknown_messages(workspace_id=w.ws, now=now)
        with (
            patch("app.modules.sending.reconciliation_service.ProviderRegistry.get", return_value=provider),
            patch("app.modules.sending.reconciliation_service.decrypt_credentials", return_value={"access_token": "t"}),
            patch.object(SendingRepository, "get_mailbox_connection", return_value=connection),
        ):
            return ReconciliationService(session).reconcile_unknown_messages(workspace_id=w.ws, now=now)
    finally:
        session.close()


NOTHING = {"reconciled_sent": 0, "pending": 0, "unsupported": 0}


class TestReconciliation:
    @pytest.mark.parametrize(
        ("provider", "rfc", "result"),
        [("SMTP", "<m@acme.test>", "unsupported_by_protocol"), ("GMAIL", None, "no_message_id")],
    )
    def test_an_unreconcilable_message_is_audited_once_and_never_checked_again(
        self, su, session_factory, provider, rfc, result
    ):
        w, message, attempt = unknown_message(su, session_factory, provider=provider, rfc=rfc)

        assert reconcile(session_factory, w, NOW)["unsupported"] == 1
        total = su.execute("SELECT count(*) FROM public.audit_events").fetchone()[0]
        for tick in range(1, 20):
            assert reconcile(session_factory, w, NOW + timedelta(days=tick)) == NOTHING

        assert audits(su, message, UNSUPPORTED) == 1
        assert su.execute("SELECT count(*) FROM public.audit_events").fetchone()[0] == total
        assert meta(su, attempt)["state"] == "STOPPED"
        assert meta(su, attempt)["lookup_result"] == result
        assert su.execute("SELECT status FROM public.messages WHERE id=%s", [message]).fetchone()[0] == "UNKNOWN_OUTCOME"

    def test_a_message_the_old_code_already_audited_gets_no_further_event(self, su, session_factory):
        w, message, attempt = unknown_message(su, session_factory, provider="SMTP")
        set_meta(su, attempt, {"last_checked_at": NOW.isoformat(), "lookup_result": "unsupported_by_protocol"})

        assert reconcile(session_factory, w, NOW)["unsupported"] == 1
        assert reconcile(session_factory, w, NOW + timedelta(days=1)) == NOTHING
        assert audits(su, message, UNSUPPORTED) == 0

    def test_a_message_not_found_is_looked_up_less_and_less_often_then_no_more(self, su, session_factory):
        w, message, attempt = unknown_message(su, session_factory, provider="GMAIL")
        provider = gmail()
        now, waits = NOW, []
        for _ in range(MAX_LOOKUPS):
            assert reconcile(session_factory, w, now, provider)["pending"] == 1
            assert reconcile(session_factory, w, now + timedelta(seconds=5), provider) == NOTHING  # next tick
            if meta(su, attempt)["state"] == "STOPPED":
                break
            due = datetime.fromisoformat(meta(su, attempt)["next_check_at"])
            waits.append(due - now)
            now = due

        assert provider.lookup_message.call_count == MAX_LOOKUPS
        assert waits == sorted(waits) and waits[0] == timedelta(minutes=1) and waits[-1] == timedelta(hours=24)
        assert reconcile(session_factory, w, now + timedelta(days=365), provider) == NOTHING
        assert audits(su, message, CHECKED) == 1

    def test_the_old_uncapped_check_count_does_not_stop_a_message_at_once(self, su, session_factory):
        w, _, attempt = unknown_message(su, session_factory, provider="GMAIL")
        set_meta(su, attempt, {"lookup_result": "not_found", "check_count": 60000})
        reconcile(session_factory, w, NOW, gmail())
        assert (meta(su, attempt)["state"], meta(su, attempt)["check_count"]) == ("WAITING", 1)

    def test_a_later_lookup_still_confirms_the_send(self, su, session_factory):
        w, message, attempt = unknown_message(su, session_factory, provider="GMAIL")
        reconcile(session_factory, w, NOW, gmail())
        found = gmail(ProviderSendResult(status="ACCEPTED", provider_message_id=str(uuid.uuid4()), accepted_at=NOW))
        assert reconcile(session_factory, w, NOW + timedelta(minutes=2), found)["reconciled_sent"] == 1
        assert su.execute("SELECT status FROM public.messages WHERE id=%s", [message]).fetchone()[0] == "SENT"
        assert audits(su, message, "message.reconciled_accepted") == 1

    def test_missing_credentials_wait_without_using_up_the_lookups(self, su, session_factory):
        w, message, attempt = unknown_message(su, session_factory, provider="GMAIL")
        now = NOW
        for _ in range(MAX_LOOKUPS + 3):
            assert reconcile(session_factory, w, now, gmail(), connection=None)["pending"] == 1
            assert reconcile(session_factory, w, now + timedelta(seconds=5), gmail(), connection=None) == NOTHING
            now += timedelta(hours=25)
        assert meta(su, attempt)["state"] == "WAITING"  # a reconnected mailbox is still looked up
        assert meta(su, attempt).get("check_count", 0) == 0
        assert audits(su, message, CHECKED) == 0

    def test_finished_messages_do_not_starve_a_new_one(self, su, session_factory):
        w, _, _ = unknown_message(su, session_factory, provider="SMTP")
        reconcile(session_factory, w, NOW)
        session = session_factory()
        try:
            assert ReconciliationService(session).reconcile_unknown_messages(workspace_id=w.ws, limit=1, now=NOW) == NOTHING
        finally:
            session.close()


class TestDeferrals:
    def requeue(self, su, w) -> int:
        """What the scheduler does when the message is due again."""
        replica(
            su,
            "UPDATE public.messages SET status='QUEUED', dispatch_origin='SCHEDULED', "
            "claim_expires_at=now()+interval '5 minutes', due_at=now() WHERE id=%s",
            [w.message1_id],
        )
        return su.execute("SELECT dispatch_generation FROM public.messages WHERE id=%s", [w.message1_id]).fetchone()[0]

    def test_a_message_deferred_all_day_for_one_reason_is_audited_once(self, su, session_factory):
        w = claimed_message(su, with_limit=False)
        for _ in range(4):
            outcome = execute(session_factory, w, w.message1_id, MagicMock(), self.requeue(su, w))
            assert outcome.reason == "mailbox_limits_missing"
        assert audits(su, w.message1_id, "message.send_deferred") == 1

    def test_an_enrollment_that_stopped_is_audited_once(self, su, session_factory):
        w = claimed_message(su)
        replica(su, "UPDATE public.campaign_enrollments SET state='STOPPED', stop_reason='REMOVED', next_step_id=NULL, next_sequence_position=NULL WHERE id=%s", [w.enrollment_id])
        for _ in range(3):
            assert execute(session_factory, w, w.message1_id, MagicMock(), self.requeue(su, w)).reason == "enrollment_not_active"
        assert audits(su, w.message1_id, "message.send_deferred") == 1

    def test_another_reason_is_audited_too(self, su, session_factory):
        w = claimed_message(su, with_limit=False)
        execute(session_factory, w, w.message1_id, MagicMock(), self.requeue(su, w))
        replica(su, "UPDATE public.campaigns SET status='PAUSED' WHERE id=%s", [w.campaign_id])
        execute(session_factory, w, w.message1_id, MagicMock(), self.requeue(su, w))
        assert audits(su, w.message1_id, "message.send_deferred") == 2

    def test_a_limiter_outage_is_audited_once_per_message(self, su, session_factory):
        w = claimed_message(su)
        limiter = MagicMock()
        for n in range(3):
            limiter.current_generation.side_effect = RateLimitUnavailable(f"connection {n} refused")
            assert execute(session_factory, w, w.message1_id, limiter, self.requeue(su, w)).reason == "rate_limit_unavailable"
        assert audits(su, w.message1_id, "message.rate_limit_unavailable") == 1


def flood(conn, ws, target, action: str, count: int, *, hours_ago: float = 1) -> None:
    conn.execute(
        "INSERT INTO public.audit_events (workspace_id, actor_kind, action, target_type, target_id, recorded_at) "
        "SELECT %s,'SYSTEM',%s,'message',%s, now() - make_interval(secs => %s) + n * interval '1 millisecond' "
        "FROM generate_series(1,%s) n",
        [ws, action, target, hours_ago * 3600, count],
    )


class TestVolumeAlert:
    def test_only_an_action_over_the_threshold_today_is_reported(self, su, session_factory, caplog):
        w = world(su, members=1)
        flood(su, w.ws, uuid.uuid4(), "test.noisy", 60)
        flood(su, w.ws, uuid.uuid4(), "test.quiet", 50)
        flood(su, w.ws, uuid.uuid4(), "test.old", 60, hours_ago=48)
        with session_factory() as session:
            found = dict(find_noisy_audit_actions(session, threshold=50))
        assert found.get("test.noisy") == 60
        assert "test.quiet" not in found and "test.old" not in found

        with session_factory() as session, caplog.at_level(logging.ERROR):
            log_noisy_audit_actions(session, threshold=50)
        assert "AUDIT_VOLUME_HIGH action=test.noisy rows_24h=60" in caplog.text

    def test_the_scheduler_reads_no_more_than_action_and_time(self, su):
        granted = su.execute(
            "SELECT array_agg(attname::text ORDER BY attname) FROM pg_attribute WHERE attrelid='public.audit_events'::regclass "
            "AND attnum>0 AND NOT attisdropped AND has_column_privilege('app_scheduler', attrelid, attname, 'SELECT')"
        ).fetchone()[0]
        assert granted == ["action", "recorded_at"]

    def test_without_the_migration_the_check_says_so_and_does_not_fail(self, caplog):
        from sqlalchemy import create_engine
        from sqlalchemy.orm import Session

        with throwaway_database(up_to=58) as old:
            engine = create_engine("postgresql+psycopg://" + old.split("://", 1)[1])
            with Session(engine) as session, caplog.at_level(logging.WARNING):
                assert log_noisy_audit_actions(session) == 0
            engine.dispose()
        assert "AUDIT_VOLUME_CHECK_SKIPPED reason=migration_0059_missing" in caplog.text


class TestCleanup:
    @pytest.fixture()
    def db(self):
        with throwaway_database(supabase_like=True) as value:
            with psycopg.connect(value, autocommit=True) as root:
                yield value, root

    def seed(self, root):
        w = world(root, members=2)
        messages = [add_message(root, w, i, due_at=NOW) for i in range(2)]
        for m in messages:
            flood(root, w.ws, m, UNSUPPORTED, 3000)
        flood(root, w.ws, messages[0], CHECKED, 7)
        return messages

    def rows(self, root, action):
        return root.execute(
            "SELECT target_id, id FROM public.audit_events WHERE action=%s ORDER BY 1, recorded_at", [action]
        ).fetchall()

    def test_it_keeps_the_first_row_per_message_and_every_other_action(self, db):
        value, root = db
        messages = self.seed(root)
        before = self.rows(root, UNSUPPORTED)
        first = {m: next(i for t, i in before if t == m) for m in messages}

        with psycopg.connect(as_user(value, MIGRATOR), autocommit=True) as conn:
            dry = cleanup.run(conn, apply=False)
            assert (dry.before, dry.kept, dry.deleted) == (6000, 2, 0)
            assert len(self.rows(root, UNSUPPORTED)) == 6000

            done = cleanup.run(conn, apply=True, pages_per_batch=10, pause_seconds=0)
            assert (done.before, done.kept, done.deleted, done.after) == (6000, 2, 5998, 2)
            assert done.batches > 1
            assert cleanup.run(conn, apply=True, pause_seconds=0).deleted == 0  # repeatable

        assert dict(self.rows(root, UNSUPPORTED)) == first
        assert len(self.rows(root, CHECKED)) == 7
        assert root.execute(
            "SELECT after_state->>'deleted' FROM public.platform_audit_events WHERE action='audit_events.cleanup'"
        ).fetchall() == [("5998",)]

    def test_a_role_that_row_security_would_silently_stop_is_refused(self, db):
        value, root = db
        self.seed(root)
        root.execute("CREATE ROLE plain LOGIN")
        root.execute("GRANT SELECT, DELETE ON public.audit_events TO plain")
        try:
            with psycopg.connect(as_user(value, "plain"), autocommit=True) as conn:
                with pytest.raises(cleanup.WrongRole):
                    cleanup.run(conn, apply=True)
        finally:
            root.execute("DROP OWNED BY plain")
            root.execute("DROP ROLE plain")
        assert len(self.rows(root, UNSUPPORTED)) == 6000
