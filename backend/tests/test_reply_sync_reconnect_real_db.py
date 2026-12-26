"""I-80 and unlinked inbox replies against a REAL PostgreSQL (pgserver).

The sync auth-failure bookkeeping runs as the real `app_worker_sync` and
`app_worker_general` roles; the inbox read runs as `app_api` under RLS. No
provider is called (a fake raises the auth failure) and nothing touches the
production-linked Supabase project.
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

from app.core.errors import AppError
from app.modules.inbox.repository import InboxRepository
from app.modules.inbox.schemas import ConversationFilter
from app.modules.mailboxes.providers.base import EmailProvider, ProviderCapability
from app.modules.mailboxes.reconnect import mark_reconnect_required
from app.modules.replies.service import ReplySyncService
from tests.support.pause_support import api
from tests.support.real_pg import throwaway_database
from tests.support.real_seed import World, _insert, seed_world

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


def gmail_world(su) -> World:
    """A CONNECTED Gmail mailbox with a read-scoped connection at generation 1."""
    w = seed_world(su, running=False, campaign_type="STANDARD", members=1, enroll_first=False, config={})
    su.execute("SET session_replication_role = replica")
    su.execute(
        "UPDATE public.mailboxes SET provider='GMAIL', connection_state='CONNECTED', health_state='HEALTHY', "
        "connected_generation=current_connection_generation, provider_account_id='acct-'||id::text WHERE id=%s",
        [w.mailbox_id],
    )
    su.execute(
        "INSERT INTO public.mailbox_connections (workspace_id, mailbox_id, generation, auth_mechanism, "
        "credential_ciphertext, encryption_key_id, nonce, granted_scopes, expires_at) "
        "SELECT workspace_id, id, current_connection_generation, 'OAUTH', decode('01','hex'), 'k1', "
        "decode('000102030405060708090a0b','hex'), "
        "'[\"https://www.googleapis.com/auth/gmail.readonly\"]'::jsonb, now() + interval '1 hour' "
        "FROM public.mailboxes WHERE id=%s",
        [w.mailbox_id],
    )
    su.execute("SET session_replication_role = origin")
    return w


def revoked_provider() -> MagicMock:
    provider = MagicMock(spec=EmailProvider)
    provider.capabilities = {ProviderCapability.REPLY_SYNC, ProviderCapability.CREDENTIAL_REFRESH}
    provider.sync_inbound_messages.side_effect = AppError(
        "auth_failure", "Gmail authorization has expired or been revoked.", status_code=422
    )
    return provider


def sync(session_factory, w: World, provider: MagicMock):
    session = session_factory()
    try:
        with patch("app.modules.replies.service.decrypt_credentials", return_value={"access_token": "t"}):
            return ReplySyncService(session, providers={"GMAIL": provider}).sync_mailbox(
                workspace_id=w.ws, mailbox_id=w.mailbox_id
            )
    finally:
        session.close()


def mailbox(su, w: World) -> dict:
    cur = su.execute(
        "SELECT m.connection_state, m.health_state, m.connected_generation, m.sync_state, "
        "s.status AS sync_status, s.failure_count "
        "FROM public.mailboxes m LEFT JOIN public.mailbox_sync_states s "
        "ON s.workspace_id = m.workspace_id AND s.mailbox_id = m.id WHERE m.id=%s",
        [w.mailbox_id],
    )
    return dict(zip([d.name for d in cur.description], cur.fetchone(), strict=True))


def notified(su, w: World) -> set[uuid.UUID]:
    rows = su.execute(
        "SELECT recipient_user_id FROM public.notifications WHERE workspace_id=%s AND type='mailbox.reconnect_required'",
        [w.ws],
    ).fetchall()
    return {r[0] for r in rows}


def test_auth_failure_requires_reconnect_notifies_managers_once_and_reconnect_rearms(session_factory, su) -> None:
    w = gmail_world(su)
    provider = revoked_provider()

    first = sync(session_factory, w, provider)

    assert first.status == "RECONNECT_REQUIRED"
    row = mailbox(su, w)
    assert (row["connection_state"], row["health_state"], row["connected_generation"]) == ("RECONNECT_REQUIRED", "DEGRADED", None)
    gen = su.execute("SELECT current_connection_generation FROM public.mailboxes WHERE id=%s", [w.mailbox_id]).fetchone()[0]
    assert gen == 2  # moved forward: fences workers holding the revoked credential
    assert row["sync_state"] == "UNAVAILABLE" and row["sync_status"] == "UNAVAILABLE"
    assert notified(su, w) == {w.owner, w.manager}  # not the MEMBER
    summary = su.execute(
        "SELECT summary, resource_link FROM public.notifications WHERE workspace_id=%s LIMIT 1", [w.ws]
    ).fetchone()
    assert summary == ("Mailbox sender@acme.test needs reconnecting. Replies can't be read.", f"/app/mailboxes/{w.mailbox_id}")

    # No retry loop: the next run parks without calling the provider, and no
    # second notification appears.
    second = sync(session_factory, w, provider)
    assert second.status == "NOT_CONNECTED"
    assert provider.sync_inbound_messages.call_count == 1
    assert len(notified(su, w)) == 2
    assert su.execute("SELECT count(*) FROM public.notifications WHERE workspace_id=%s", [w.ws]).fetchone()[0] == 2

    # Reconnect: a new CONNECTED generation; the scheduler's discovery re-arms sync.
    su.execute("SET session_replication_role = replica")
    su.execute(
        "UPDATE public.mailboxes SET connection_state='CONNECTED', health_state='HEALTHY', "
        "current_connection_generation = current_connection_generation + 1, "
        "connected_generation = current_connection_generation + 1 WHERE id=%s",
        [w.mailbox_id],
    )
    su.execute(
        "INSERT INTO public.mailbox_connections (workspace_id, mailbox_id, generation, auth_mechanism, "
        "credential_ciphertext, encryption_key_id, nonce) "
        "SELECT workspace_id, id, current_connection_generation, 'OAUTH', decode('01','hex'), 'k1', "
        "decode('000102030405060708090a0b','hex') FROM public.mailboxes WHERE id=%s",
        [w.mailbox_id],
    )
    su.execute("SET session_replication_role = origin")
    session = session_factory()
    try:
        ReplySyncService(session).ensure_sync_states()
    finally:
        session.close()
    row = mailbox(su, w)
    assert row["connection_state"] == "CONNECTED" and row["sync_status"] == "INITIALIZING"
    assert row["failure_count"] == 0


def test_auth_failure_does_not_overwrite_a_newer_connection(session_factory, su) -> None:
    w = gmail_world(su)
    session = session_factory()
    try:
        service = ReplySyncService(session)
        # The failing credential was generation 1, but a reconnect already made 2.
        su.execute("SET session_replication_role = replica")
        su.execute(
            "UPDATE public.mailboxes SET current_connection_generation = 2, connected_generation = 2 WHERE id=%s",
            [w.mailbox_id],
        )
        su.execute("SET session_replication_role = origin")
        changed = mark_reconnect_required(
            service.session, role="app_worker_sync", workspace_id=w.ws, mailbox_id=w.mailbox_id,
            generation=1, provider="GMAIL", source="reply_sync", mailbox_label=None,
        )
        session.commit()
    finally:
        session.close()
    assert changed is False
    assert mailbox(su, w)["connection_state"] == "CONNECTED"


# ---------------------------------------------------------------------------
# inbox read as app_api
# ---------------------------------------------------------------------------


def _reply(su, w: World, *, in_reply_to=None, references=None, status="UNRESOLVED") -> uuid.UUID:
    conv = uuid.uuid4()
    su.execute("SET session_replication_role = replica")
    _insert(su, "conversations", id=conv, workspace_id=w.ws, mailbox_id=w.mailbox_id, latest_activity_at=datetime.now(UTC))
    _insert(
        su,
        "inbound_messages",
        id=uuid.uuid4(),
        workspace_id=w.ws,
        mailbox_id=w.mailbox_id,
        conversation_id=conv,
        connection_generation=1,
        provider_message_id=f"p-{conv}",
        in_reply_to=in_reply_to,
        references_header=references,
        participants={"from": {"address": "someone@lead.example"}},
        subject="Re: hello",
        received_at=datetime.now(UTC) - timedelta(minutes=1),
        association_status=status,
    )
    su.execute("SET session_replication_role = origin")
    return conv


def test_inbox_lists_unlinked_and_test_replies_under_rls(session_factory, su) -> None:
    w = gmail_world(su)
    other = gmail_world(su)
    su.execute("SET session_replication_role = replica")
    _insert(
        su,
        "messages",
        id=uuid.uuid4(),
        workspace_id=w.ws,
        purpose="CONTROLLED_TEST",
        controlled_send_authorization_id=uuid.uuid4(),
        mailbox_id=w.mailbox_id,
        address_id=w.address_ids[0],
        rfc_message_id="test-77@acme.test",
    )
    su.execute("SET session_replication_role = origin")
    test_reply = _reply(su, w, in_reply_to="<TEST-77@acme.test>", status="MATCHED")
    junk = _reply(su, w, in_reply_to="<unrelated@else.example>")
    # Same Message-ID quoted in another tenant must not surface there or here.
    theirs = _reply(su, other, in_reply_to="<test-77@acme.test>")

    session, ctx = api(session_factory, w, "MEMBER")
    try:
        repo = InboxRepository(session)
        page = repo.list_conversations(workspace_id=w.ws)
        unlinked = repo.list_conversations(workspace_id=w.ws, filter_mode=ConversationFilter.UNLINKED)
    finally:
        session.rollback()
        session.close()

    ids = {i.id for i in page.items}
    assert test_reply in ids and junk not in ids and theirs not in ids
    item = next(i for i in page.items if i.id == test_reply)
    assert item.is_linked is False and item.is_test_reply is True
    assert {i.id for i in unlinked.items} == {test_reply}

    session, _ = api(session_factory, other, "MEMBER")
    try:
        assert InboxRepository(session).list_conversations(workspace_id=other.ws).items == []
    finally:
        session.rollback()
        session.close()
