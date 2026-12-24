"""I-81: a provider AUTH_FAILURE during a campaign send or a Send-test marks the
mailbox RECONNECT_REQUIRED without tripping app_guard_mailbox_generation (0009),
against a REAL PostgreSQL on the Supabase-like mimic (migrations run as the
non-superuser owner, the backend connects as that login role and SETs the
runtime roles app_worker_send / app_api / app_connection).

The provider is a fake and nothing is sent; nothing touches the production-linked
Supabase project.
"""

# ruff: noqa: E402, E501
from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("pgserver")
psycopg = pytest.importorskip("psycopg")

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.config import Settings
from app.core.errors import AppError
from app.modules.mailboxes.providers.base import (
    EmailProvider,
    ErrorCategory,
    ProviderCapability,
    ProviderSendResult,
)
from app.modules.mailboxes.repository import MailboxRepository
from app.modules.mailboxes.service import MailboxService
from app.modules.sending.service import SendingService
from tests.support.pause_support import add_message, api
from tests.support.real_pg import MIGRATOR, as_user, throwaway_database
from tests.support.real_seed import World
from tests.test_late_provider_result_real_db import load, sending
from tests.test_same_thread_real_db import replica

pytestmark = pytest.mark.filterwarnings("ignore")

AUTH_REJECTED = ProviderSendResult(
    status="DEFINITIVELY_REJECTED", error_category=ErrorCategory.AUTH_FAILURE, error_code="http_401"
)


@pytest.fixture(scope="module")
def uri():
    with throwaway_database(supabase_like=True) as value:
        yield value


@pytest.fixture(scope="module")
def session_factory(uri):
    login = as_user(uri, MIGRATOR)  # the backend's login role, as on Supabase
    engine = create_engine("postgresql+psycopg://" + login.split("://", 1)[1], future=True)
    yield sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)
    engine.dispose()


@pytest.fixture()
def su(uri):
    conn = psycopg.connect(uri, autocommit=True)
    yield conn
    conn.close()


def gmail(su, w: World, *, expires_in: timedelta = timedelta(hours=1)) -> None:
    """Make the seeded mailbox a CONNECTED Gmail one with a stored credential."""
    su.execute("SET session_replication_role = replica")
    su.execute(
        "UPDATE public.mailboxes SET provider='GMAIL', connection_state='CONNECTED', health_state='HEALTHY', "
        "connected_generation=current_connection_generation WHERE id=%s",
        [w.mailbox_id],
    )
    su.execute(
        "INSERT INTO public.mailbox_connections (workspace_id, mailbox_id, generation, auth_mechanism, "
        "credential_ciphertext, encryption_key_id, nonce, expires_at) "
        "SELECT workspace_id, id, current_connection_generation, 'OAUTH', decode('01','hex'), 'k1', "
        "decode('000102030405060708090a0b','hex'), now() + %s FROM public.mailboxes WHERE id=%s",
        [expires_in, w.mailbox_id],
    )
    su.execute("SET session_replication_role = origin")


def fake_provider(*, refresh: bool = False) -> MagicMock:
    provider = MagicMock(spec=EmailProvider)
    provider.capabilities = {ProviderCapability.CREDENTIAL_REFRESH} if refresh else set()
    provider.refresh_token.side_effect = AppError("auth_failure", "invalid_grant", status_code=422)
    provider.send_message.return_value = AUTH_REJECTED
    return provider


def campaign_send(session_factory, w: World, message, attempt, provider: MagicMock, ctx=None):
    """The worker's provider call + finalize for a claimed attempt, as app_worker_send."""
    ctx = ctx or load(session_factory, w, message)
    session = session_factory()
    try:
        service = SendingService(session, settings=Settings.current(), rate_limiter=MagicMock())
        with (
            patch("app.modules.sending.service.ProviderRegistry.get", return_value=provider),
            patch("app.modules.sending.service.decrypt_credentials", return_value={"access_token": "t", "refresh_token": "r"}),
        ):
            return service._invoke_provider_and_finalize(
                attempt, ctx, ctx.mailbox_current_connection_generation, policies=[], granted_at=datetime.now(UTC)
            )
    finally:
        session.close()


def mailbox(su, w: World) -> tuple:
    return su.execute(
        "SELECT connection_state, health_state, connected_generation, current_connection_generation "
        "FROM public.mailboxes WHERE id=%s",
        [w.mailbox_id],
    ).fetchone()


def notifications(su, w: World) -> list[tuple]:
    return su.execute(
        "SELECT recipient_user_id, summary FROM public.notifications "
        "WHERE workspace_id=%s AND type='mailbox.reconnect_required' ORDER BY recipient_user_id",
        [w.ws],
    ).fetchall()


def message_state(su, message, attempt) -> tuple:
    m = su.execute(
        "SELECT status, hold_reason, next_retry_at, retry_count FROM public.messages WHERE id=%s", [message]
    ).fetchone()
    a = su.execute(
        "SELECT evidence_state, error_category FROM public.message_attempts WHERE id=%s", [attempt]
    ).fetchone()
    return (*m, *a)


def in_flight(su, w: World, i: int) -> tuple[uuid.UUID, uuid.UUID]:
    """Another claimed message with its PREPARED attempt on generation 1."""
    message = add_message(su, w, i, status="SENDING", due_at=datetime.now(UTC) - timedelta(minutes=1))
    attempt = uuid.uuid4()
    replica(
        su,
        """INSERT INTO public.message_attempts
           (id, workspace_id, message_id, mailbox_id, ordinal, invocation_owner, credential_generation,
            authorization_deadline, dispatch_generation, evidence_state, started_at)
           VALUES (%s,%s,%s,%s,1,'worker-send:t',1,now() + interval '30 seconds',1,'PREPARED',now())""",
        [attempt, w.ws, message, w.mailbox_id],
    )
    return message, attempt


def test_campaign_send_auth_failure_holds_the_message_and_requires_reconnect(session_factory, su) -> None:
    w, message, attempt = sending(su)
    gmail(su, w)
    m2, a2 = in_flight(su, w, 1)
    ctx2 = load(session_factory, w, m2)  # a second worker loaded it before the failure
    provider = fake_provider()

    outcome = campaign_send(session_factory, w, message, attempt, provider)

    assert (outcome.outcome, outcome.reason) == ("RETRY_SCHEDULED", "AUTH_FAILURE")
    assert provider.send_message.call_count == 1
    status, hold, retry_at, retries, evidence, category = message_state(su, message, attempt)
    assert (status, hold, evidence, category) == ("RETRY_SCHEDULED", "mailbox_reauth_required", "REJECTED", "AUTH_FAILURE")
    assert retries == 0  # a hold for reauth, not a counted retry
    assert timedelta(minutes=55) < retry_at - datetime.now(UTC) <= timedelta(hours=1)
    # Left CONNECTED with a forward-moved generation: workers holding the
    # revoked credential (generation 1) are fenced.
    assert mailbox(su, w) == ("RECONNECT_REQUIRED", "DEGRADED", None, 2)
    rows = notifications(su, w)
    assert {r[0] for r in rows} == {w.owner, w.manager}  # not the MEMBER
    assert rows[0][1] == "Mailbox sender@acme.test needs reconnecting. Sending from it is on hold."

    # The second worker's send fails on the same broken generation: its message
    # is held the same way, the mailbox is untouched, no second notification.
    out2 = campaign_send(session_factory, w, m2, a2, provider, ctx=ctx2)
    assert out2.outcome == "RETRY_SCHEDULED"
    assert message_state(su, m2, a2)[:2] == ("RETRY_SCHEDULED", "mailbox_reauth_required")
    assert mailbox(su, w) == ("RECONNECT_REQUIRED", "DEGRADED", None, 2)
    assert len(notifications(su, w)) == 2


def test_campaign_refresh_rejected_before_send_holds_without_calling_the_provider(session_factory, su) -> None:
    w, message, attempt = sending(su)
    gmail(su, w, expires_in=timedelta(minutes=1))  # forces a refresh
    provider = fake_provider(refresh=True)

    outcome = campaign_send(session_factory, w, message, attempt, provider)

    assert (outcome.outcome, outcome.reason) == ("RETRY_SCHEDULED", "AUTH_FAILURE")
    provider.send_message.assert_not_called()
    status, hold, _, _, evidence, category = message_state(su, message, attempt)
    assert (status, hold, evidence, category) == ("RETRY_SCHEDULED", "mailbox_reauth_required", "NOT_INVOKED", "AUTH_FAILURE")
    assert mailbox(su, w) == ("RECONNECT_REQUIRED", "DEGRADED", None, 2)
    assert {r[0] for r in notifications(su, w)} == {w.owner, w.manager}


def test_send_test_refresh_rejected_requires_reconnect_as_app_api(session_factory, su) -> None:
    w, _, _ = sending(su)
    gmail(su, w, expires_in=timedelta(minutes=1))
    provider = fake_provider(refresh=True)
    session, ctx = api(session_factory, w, "MANAGER")
    try:
        with (
            patch("app.modules.mailboxes.service.ProviderRegistry.get", return_value=provider),
            patch("app.modules.mailboxes.service.decrypt_credentials", return_value={"access_token": "t", "refresh_token": "r"}),
            pytest.raises(AppError) as raised,
        ):
            MailboxService(MailboxRepository(session)).send_controlled_test_email(ctx.workspace_id, ctx.user_id, w.mailbox_id, "qa@acme.test")
        session.rollback()  # what session_scope does when the request raises
    finally:
        session.close()

    assert (raised.value.code, raised.value.status_code) == ("auth_failure", 422)
    provider.send_message.assert_not_called()
    assert mailbox(su, w) == ("RECONNECT_REQUIRED", "DEGRADED", None, 2)
    assert {r[0] for r in notifications(su, w)} == {w.owner, w.manager}
    assert su.execute(
        "SELECT count(*) FROM public.messages WHERE workspace_id=%s AND purpose='CONTROLLED_TEST'", [w.ws]
    ).fetchone()[0] == 0
