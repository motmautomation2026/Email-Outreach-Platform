"""CC/BCC through planning and sending (ADR-0027 D3-D7, D14) against a REAL
PostgreSQL (pgserver). The provider and the rate limiter are fakes: no email is
sent and nothing touches Supabase."""

# ruff: noqa: E402, E501
from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

pytest.importorskip("pgserver")
psycopg = pytest.importorskip("psycopg")

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.modules.campaigns.message_rendering import compute_content_digest
from tests.support.pause_support import add_message, world
from tests.support.real_pg import throwaway_database
from tests.test_campaign_pause_safety_real_db import _claim, _execute, fake_provider
from tests.test_campaign_paused_edits_real_db import freeze
from tests.test_same_thread_real_db import (
    progress,
    replica,
    scalar,
    sent_parent,
    thread_step2,
)

pytestmark = pytest.mark.filterwarnings("ignore")


@pytest.fixture(scope="module")
def uri():
    with throwaway_database() as value:
        yield value


@pytest.fixture(scope="module")
def session_factory(uri):
    engine = create_engine(
        "postgresql+psycopg://" + uri.split("://", 1)[1], future=True
    )
    yield sessionmaker(
        bind=engine, autoflush=False, expire_on_commit=False, future=True
    )
    engine.dispose()


@pytest.fixture()
def su(uri):
    conn = psycopg.connect(uri, autocommit=True)
    yield conn
    conn.close()


def configure(
    su, w, *, cc=(), bcc=(), step=None, mode="INHERIT", step_cc=(), step_bcc=()
) -> None:
    replica(
        su,
        "UPDATE public.campaigns SET email_cc=%s, email_bcc=%s WHERE id=%s",
        [list(cc), list(bcc), w.campaign_id],
    )
    if step is not None:
        replica(
            su,
            "UPDATE public.sequence_steps SET email_cc_mode=%s, email_cc=%s, email_bcc=%s WHERE id=%s",
            [mode, list(step_cc), list(step_bcc), step],
        )


def message_row(su, enrollment, step) -> dict:
    cur = su.execute(
        "SELECT id, content_subject, content_body_html, content_digest, cc_addresses, bcc_addresses "
        "FROM public.messages WHERE enrollment_id=%s AND step_id=%s",
        [enrollment, step],
    )
    return dict(zip([d.name for d in cur.description], cur.fetchone(), strict=True))


def follow_up(session_factory, su, w, parent) -> dict:
    enrollment = scalar(
        su, "SELECT enrollment_id FROM public.messages WHERE id=%s", parent
    )
    progress(session_factory, w, datetime.now(UTC))
    return message_row(su, enrollment, w.step2)


# --- render (D3) ----------------------------------------------------------------


def test_follow_up_freezes_resolved_cc_and_its_digest_covers_it(
    session_factory, su
) -> None:
    w = world(su)
    freeze(su, w)
    configure(
        su,
        w,
        cc=["boss@acme.test", "{{custom.missing}}", "LEAD0@target0.test"],
        bcc=["crm@acme.test"],
    )
    child = follow_up(session_factory, su, w, sent_parent(su, w))
    # {{custom.missing}} is empty and LEAD0@target0.test is the To address: both dropped.
    assert child["cc_addresses"] == ["boss@acme.test"]
    assert child["bcc_addresses"] == ["crm@acme.test"]
    assert child["content_digest"] == compute_content_digest(
        child["content_subject"],
        child["content_body_html"],
        1,
        cc=("boss@acme.test",),
        bcc=("crm@acme.test",),
    )


def test_without_cc_the_message_and_digest_are_as_before(session_factory, su) -> None:
    w = world(su)
    freeze(su, w)
    child = follow_up(session_factory, su, w, sent_parent(su, w))
    assert child["cc_addresses"] == [] and child["bcc_addresses"] == []
    assert child["content_digest"] == compute_content_digest(
        child["content_subject"], child["content_body_html"], 1
    )


def test_step_none_and_replace_override_the_campaign(session_factory, su) -> None:
    w = world(su)
    freeze(su, w)
    configure(su, w, cc=["boss@acme.test"], step=w.step2, mode="NONE")
    assert follow_up(session_factory, su, w, sent_parent(su, w))["cc_addresses"] == []

    w = world(su)
    freeze(su, w)
    configure(
        su,
        w,
        cc=["boss@acme.test"],
        step=w.step2,
        mode="REPLACE",
        step_cc=["other@acme.test"],
    )
    assert follow_up(session_factory, su, w, sent_parent(su, w))["cc_addresses"] == [
        "other@acme.test"
    ]


def test_threaded_follow_up_keeps_the_parents_cc_and_takes_the_campaign_bcc(
    session_factory, su
) -> None:
    w = world(su)
    freeze(su, w)
    thread_step2(su, w)
    parent = sent_parent(su, w)
    replica(
        su,
        "UPDATE public.messages SET cc_addresses=ARRAY['seen-in-thread@acme.test'] WHERE id=%s",
        [parent],
    )
    configure(su, w, cc=["new-cc@acme.test"], bcc=["crm@acme.test"])
    child = follow_up(session_factory, su, w, parent)
    assert child["cc_addresses"] == ["seen-in-thread@acme.test"]
    assert child["bcc_addresses"] == ["crm@acme.test"]


# --- send (D4, D5, D7) ------------------------------------------------------------


def ready_to_send(su, w, *, cc=(), bcc=()):
    """Lead 0's first email, due now, frozen with the given CC/BCC."""
    message = add_message(su, w, 0, due_at=datetime.now(UTC) - timedelta(minutes=5))
    row = su.execute(
        "SELECT content_subject, content_body_html FROM public.messages WHERE id=%s",
        [message],
    ).fetchone()
    replica(
        su,
        "UPDATE public.messages SET cc_addresses=%s, bcc_addresses=%s, content_digest=%s WHERE id=%s",
        [
            list(cc),
            list(bcc),
            compute_content_digest(row[0], row[1], 1, cc=tuple(cc), bcc=tuple(bcc)),
            message,
        ],
    )
    su.execute(
        "INSERT INTO public.tenant_rate_policies (workspace_id, mailbox_id, kind, unit, window_seconds, limit_value, window_kind, min_spacing_seconds) "
        "VALUES (%s,%s,'MAILBOX','MESSAGE',86400,50,'ROLLING',0)",
        [w.ws, w.mailbox_id],
    )
    replica(
        su,
        "INSERT INTO public.mailbox_connections (workspace_id, mailbox_id, generation, auth_mechanism, "
        "credential_ciphertext, encryption_key_id, nonce) "
        "SELECT workspace_id, id, current_connection_generation, 'OAUTH', decode('01','hex'), 'k1', "
        "decode('000102030405060708090a0b','hex') FROM public.mailboxes WHERE id=%s ON CONFLICT DO NOTHING",
        [w.mailbox_id],
    )
    return message


def suppress(su, w, address: str) -> None:
    address_id = uuid.uuid4()
    replica(
        su,
        "INSERT INTO public.recipient_addresses (id, workspace_id, canonical_address, original_display) VALUES (%s,%s,%s,%s)",
        [address_id, w.ws, address, address],
    )
    replica(
        su,
        "INSERT INTO public.suppressions (workspace_id, address_id, reason, status) VALUES (%s,%s,'MANUAL','ACTIVE')",
        [w.ws, address_id],
    )


def send(session_factory, su, w, message, provider, *, at=None):
    payload = _claim(session_factory, w, message, at or datetime.now(UTC))
    outcome = _execute(session_factory, su, payload, provider)
    return outcome


def test_send_delivers_cc_and_bcc_and_counts_recipients(session_factory, su) -> None:
    w = world(su)
    message = ready_to_send(su, w, cc=["boss@acme.test"], bcc=["crm@acme.test"])
    provider = fake_provider()
    outcome = send(session_factory, su, w, message, provider)
    assert outcome.outcome == "SENT", outcome
    envelope = provider.send_message.call_args.args[1]
    assert envelope.cc_addresses == ("boss@acme.test",)
    assert envelope.bcc_addresses == ("crm@acme.test",)
    assert (
        scalar(
            su,
            "SELECT d.quantity FROM public.capacity_debits d JOIN public.message_attempts a ON a.id = d.attempt_id WHERE a.message_id=%s",
            message,
        )
        == 3
    )


def test_send_drops_suppressed_and_other_lead_copies(session_factory, su) -> None:
    w = world(su, members=2)
    suppress(su, w, "gone@acme.test")
    # Lead 1 of the same campaign must never be copied on lead 0's email.
    other = add_message(su, w, 1, due_at=datetime.now(UTC) + timedelta(days=1))
    other_address = scalar(
        su, "SELECT frozen_destination FROM public.messages WHERE id=%s", other
    )
    message = ready_to_send(
        su, w, cc=["gone@acme.test", other_address, "boss@acme.test"]
    )
    provider = fake_provider()
    assert send(session_factory, su, w, message, provider).outcome == "SENT"
    envelope = provider.send_message.call_args.args[1]
    assert envelope.cc_addresses == ("boss@acme.test",)
    assert (
        scalar(
            su,
            "SELECT d.quantity FROM public.capacity_debits d JOIN public.message_attempts a ON a.id = d.attempt_id WHERE a.message_id=%s",
            message,
        )
        == 2
    )


def test_gmail_bcc_switch_off_drops_bcc_on_gmail(
    session_factory, su, monkeypatch
) -> None:
    from app.core.config import Settings

    monkeypatch.setattr(Settings.current(), "gmail_bcc_allowed", False, raising=False)
    w = world(su)
    replica(
        su, "UPDATE public.mailboxes SET provider='GMAIL' WHERE id=%s", [w.mailbox_id]
    )
    message = ready_to_send(su, w, cc=["boss@acme.test"], bcc=["crm@acme.test"])
    provider = fake_provider()
    assert send(session_factory, su, w, message, provider).outcome == "SENT"
    envelope = provider.send_message.call_args.args[1]
    assert envelope.cc_addresses == ("boss@acme.test",) and envelope.bcc_addresses == ()


def test_tampered_cc_fails_the_snapshot_check(session_factory, su) -> None:
    w = world(su)
    message = ready_to_send(su, w, cc=["boss@acme.test"])
    replica(
        su,
        "UPDATE public.messages SET cc_addresses=ARRAY['attacker@evil.test'] WHERE id=%s",
        [message],
    )
    provider = fake_provider()
    send(session_factory, su, w, message, provider)
    assert provider.send_message.call_count == 0


def test_a_message_without_cc_sends_exactly_as_before(session_factory, su) -> None:
    w = world(su)
    message = ready_to_send(su, w)
    provider = fake_provider()
    assert send(session_factory, su, w, message, provider).outcome == "SENT"
    envelope = provider.send_message.call_args.args[1]
    assert envelope.cc_addresses == () and envelope.bcc_addresses == ()
    assert (
        scalar(
            su,
            "SELECT d.quantity FROM public.capacity_debits d JOIN public.message_attempts a ON a.id = d.attempt_id WHERE a.message_id=%s",
            message,
        )
        == 1
    )


# --- paused edits (D11) ---------------------------------------------------------------


@pytest.fixture()
def producer(monkeypatch):
    from tests.support.pause_support import FakeProducer

    fake = FakeProducer()
    monkeypatch.setattr(
        "app.services.task_dispatch.get_task_producer", lambda *a, **k: fake
    )
    monkeypatch.setattr(
        "app.modules.campaigns.preflight.unsubscribe_ready", lambda s: True
    )
    return fake


def test_a_cc_edit_while_paused_reaches_an_unsent_message(
    session_factory, su, producer
) -> None:
    from tests.support.pause_support import pause, reconcile, resume, today_at

    w = world(su)
    freeze(su, w)
    message = add_message(su, w, 0, due_at=datetime.now(UTC) + timedelta(days=1))
    pause(session_factory, su, w)
    # The database allows this only because the campaign is PAUSED.
    su.execute(
        "UPDATE public.campaigns SET email_cc=ARRAY['boss@acme.test'] WHERE id=%s",
        [w.campaign_id],
    )
    resume(session_factory, su, w)
    reconcile(session_factory, w, 2, today_at(10))
    row = su.execute(
        "SELECT content_subject, content_body_html, content_digest, cc_addresses FROM public.messages WHERE id=%s",
        [message],
    ).fetchone()
    assert row[3] == ["boss@acme.test"]
    assert row[2] == compute_content_digest(row[0], row[1], 1, cc=("boss@acme.test",))
