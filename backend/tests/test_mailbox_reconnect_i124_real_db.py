"""I-124: an SMTP mailbox whose login was rejected keeps a credential row at its new
generation, can always be reconnected with submitted credentials, and the repair
script restores rows that went missing before the fix. REAL PostgreSQL on the
Supabase-like mimic; the provider is a fake, nothing is contacted or sent."""

# ruff: noqa: E402, E501
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("pgserver")
psycopg = pytest.importorskip("psycopg")

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.crypto import decrypt_credentials, encrypt_credentials
from app.core.errors import AppError
from app.modules.mailboxes.reconnect import mark_reconnect_required
from app.modules.mailboxes.repository import MailboxRepository
from app.modules.mailboxes.schemas import SmtpUpdateRequest
from app.modules.mailboxes.service import MailboxService
from tests.support.pause_support import api
from tests.support.real_pg import MIGRATOR, as_user, throwaway_database
from tests.support.real_seed import World, _insert, seed_world

pytestmark = pytest.mark.filterwarnings("ignore")

_PATH = Path(__file__).resolve().parents[1] / "scripts" / "i124_mailbox_credential_repair.py"
_spec = importlib.util.spec_from_file_location("i124_repair", _PATH)
assert _spec and _spec.loader
repair = importlib.util.module_from_spec(_spec)
sys.modules["i124_repair"] = repair
_spec.loader.exec_module(repair)

CONFIG = {
    "host": "smtp.zoho.test", "port": 587, "security_mode": "STARTTLS", "username": "u@acme.test",
    "imap_host": "imap.zoho.test", "imap_port": 993, "imap_security_mode": "IMPLICIT_TLS",
}
SUBMITTED = {**CONFIG, "host": "smtppro.zoho.test", "password": "new-pw"}


@pytest.fixture(scope="module")
def uri():
    with throwaway_database(supabase_like=True) as value:
        yield value


@pytest.fixture(scope="module")
def session_factory(uri):
    login = as_user(uri, MIGRATOR)
    engine = create_engine("postgresql+psycopg://" + login.split("://", 1)[1], future=True)
    yield sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)
    engine.dispose()


@pytest.fixture()
def su(uri):
    conn = psycopg.connect(uri, autocommit=True)
    yield conn
    conn.close()


def smtp_world(su, *, provider: str = "SMTP") -> World:
    """A CONNECTED mailbox with its credential at generation 1."""
    w = seed_world(su, running=False, campaign_type="STANDARD", members=1, enroll_first=False, config={})
    ciphertext, key_id, nonce = encrypt_credentials({"password": "old-pw"}, w.ws, w.mailbox_id, provider)
    su.execute("SET session_replication_role = replica")
    su.execute(
        "UPDATE public.mailboxes SET provider=%s, connection_state='CONNECTED', health_state='HEALTHY', "
        "current_connection_generation=1, connected_generation=1, provider_account_id=id::text WHERE id=%s",
        [provider, w.mailbox_id],
    )
    _insert(su, "mailbox_connections", workspace_id=w.ws, mailbox_id=w.mailbox_id, generation=1,
            auth_mechanism="SMTP_PASSWORD" if provider == "SMTP" else "OAUTH", credential_ciphertext=ciphertext,
            nonce=nonce, encryption_key_id=key_id, protected_config=CONFIG if provider == "SMTP" else None)
    su.execute("SET session_replication_role = origin")
    return w


def lose_credential(su, w: World, state: str = "RECONNECT_REQUIRED") -> None:
    """Production on 28 Dec: generation 2, and only generation 1 has a row."""
    su.execute(
        "UPDATE public.mailboxes SET connection_state=%s, health_state='DEGRADED', "
        "connected_generation=NULL, current_connection_generation=2 WHERE id=%s",
        [state, w.mailbox_id],
    )


def mailbox(su, w: World) -> tuple:
    return su.execute(
        "SELECT connection_state, connected_generation, current_connection_generation FROM public.mailboxes WHERE id=%s",
        [w.mailbox_id],
    ).fetchone()


def credentials(su, w: World, provider: str = "SMTP") -> dict[int, tuple[dict, dict]]:
    """generation -> (secret, non-secret settings)"""
    rows = su.execute(
        "SELECT generation, credential_ciphertext, nonce, protected_config FROM public.mailbox_connections WHERE mailbox_id=%s",
        [w.mailbox_id],
    ).fetchall()
    return {g: (decrypt_credentials(bytes(c), bytes(n), w.ws, w.mailbox_id, provider), cfg) for g, c, n, cfg in rows}


def reject(session_factory, w: World, role: str, provider: str = "SMTP") -> bool:
    session, _ = api(session_factory, w)
    try:
        changed = mark_reconnect_required(
            session, role=role, workspace_id=w.ws, mailbox_id=w.mailbox_id, generation=1,
            provider=provider, source="reply_sync", mailbox_label="x",
        )
        session.commit()
        return changed
    finally:
        session.close()


def update(session_factory, w: World, provider: MagicMock | None = None, **fields):
    session, ctx = api(session_factory, w)
    provider = provider or MagicMock()
    try:
        with patch("app.modules.mailboxes.service.ProviderRegistry.get", return_value=provider):
            out = MailboxService(MailboxRepository(session)).update_smtp_mailbox(
                ctx.workspace_id, ctx.user_id, w.mailbox_id, SmtpUpdateRequest(**fields)
            )
        session.commit()
        return out, provider
    finally:
        session.close()


@pytest.mark.parametrize("role", ["app_worker_sync", "app_worker_send", "app_connection"])
def test_a_rejected_smtp_login_keeps_a_credential_at_the_new_generation(session_factory, su, role) -> None:
    w = smtp_world(su)

    assert reject(session_factory, w, role) is True
    assert mailbox(su, w) == ("RECONNECT_REQUIRED", None, 2)
    assert credentials(su, w)[2] == ({"password": "old-pw"}, CONFIG)

    assert reject(session_factory, w, role) is False  # a second failure on generation 1
    assert mailbox(su, w) == ("RECONNECT_REQUIRED", None, 2)
    assert set(credentials(su, w)) == {1, 2}


def test_after_a_rejection_the_form_is_prefilled_and_a_blank_password_is_rechecked(session_factory, su) -> None:
    w = smtp_world(su)
    reject(session_factory, w, "app_worker_sync")

    session, ctx = api(session_factory, w)
    detail = MailboxService(MailboxRepository(session)).get_mailbox(ctx.workspace_id, w.mailbox_id)
    session.close()
    assert detail.smtp_config and (detail.smtp_config.host, detail.smtp_config.imap_host) == ("smtp.zoho.test", "imap.zoho.test")

    _, provider = update(session_factory, w, host="smtppro.zoho.test")
    [checked] = provider.validate_connection.call_args.args
    assert (checked["host"], checked["password"]) == ("smtppro.zoho.test", "old-pw")
    provider.validate_imap.assert_called_once()
    assert mailbox(su, w) == ("CONNECTED", 3, 3)


@pytest.mark.parametrize("state", ["RECONNECT_REQUIRED", "DISCONNECTED"])
def test_submitted_credentials_reconnect_without_the_old_row(session_factory, su, state) -> None:
    w = smtp_world(su)
    lose_credential(su, w, state)

    out, provider = update(session_factory, w, **SUBMITTED)

    [checked] = provider.validate_connection.call_args.args
    assert checked == SUBMITTED
    provider.validate_imap.assert_called_once_with(SUBMITTED)
    assert out.connection_state == "CONNECTED"
    assert mailbox(su, w) == ("CONNECTED", 3, 3)
    assert credentials(su, w)[3] == ({"password": "new-pw"}, {k: v for k, v in SUBMITTED.items() if k != "password"})


@pytest.mark.parametrize(
    ("fields", "message"),
    [({"host": "smtp.zoho.test"}, "Enter the password again"), ({"password": "new-pw"}, "Enter the host")],
)
def test_missing_row_asks_for_what_is_needed_and_changes_nothing(session_factory, su, fields, message) -> None:
    w = smtp_world(su)
    lose_credential(su, w)
    provider = MagicMock()

    with pytest.raises(AppError, match=message) as raised:
        update(session_factory, w, provider, **fields)

    assert raised.value.status_code == 422
    provider.validate_connection.assert_not_called()
    assert mailbox(su, w) == ("RECONNECT_REQUIRED", None, 2)
    assert set(credentials(su, w)) == {1}


@pytest.mark.parametrize("check", ["validate_connection", "validate_imap"])
def test_credentials_the_server_refuses_are_not_stored(session_factory, su, check) -> None:
    w = smtp_world(su)
    lose_credential(su, w)
    provider = MagicMock()
    getattr(provider, check).side_effect = AppError("auth_failure", "refused", status_code=422)

    with pytest.raises(AppError, match="refused"):
        update(session_factory, w, provider, **SUBMITTED)

    assert mailbox(su, w) == ("RECONNECT_REQUIRED", None, 2)
    assert set(credentials(su, w)) == {1}


def test_an_oauth_generation_stays_free_for_a_concurrent_token_refresh(session_factory, su) -> None:
    w = smtp_world(su, provider="GMAIL")
    assert reject(session_factory, w, "app_worker_sync", "GMAIL") is True
    assert set(credentials(su, w, "GMAIL")) == {1}


def test_repair_lists_every_gap_and_restores_only_live_smtp_credentials(session_factory, su, capsys) -> None:
    broken, disconnected, oauth, no_row, healthy = (
        smtp_world(su), smtp_world(su), smtp_world(su, provider="GMAIL"), smtp_world(su), smtp_world(su),
    )
    reject(session_factory, broken, "app_worker_sync")
    su.execute("DELETE FROM public.mailbox_connections WHERE mailbox_id=%s AND generation=2", [broken.mailbox_id])
    lose_credential(su, disconnected, "DISCONNECTED")
    lose_credential(su, oauth)
    lose_credential(su, no_row)
    su.execute("DELETE FROM public.mailbox_connections WHERE mailbox_id=%s", [no_row.mailbox_id])
    mine = {w.mailbox_id: w for w in (broken, disconnected, oauth, no_row, healthy)}

    def actions(apply: bool) -> dict:
        return {g.mailbox_id: g.action for g in repair.run(session_factory, apply=apply) if g.mailbox_id in mine}

    expected = {
        broken.mailbox_id: "RESTORE",
        disconnected.mailbox_id: "NONE_DISCONNECTED",
        oauth.mailbox_id: "RECONNECT_OAUTH",
        no_row.mailbox_id: "ENTER_PASSWORD",
    }
    assert actions(apply=False) == expected
    assert set(credentials(su, broken)) == {1}  # dry run wrote nothing

    with patch("app.db.session.make_session_factory", return_value=session_factory):
        assert repair.main([]) == 0
    printed = capsys.readouterr().out
    assert "DRY RUN (nothing changed)" in printed and "reply_sync" in printed and "old-pw" not in printed

    assert actions(apply=True) == expected
    assert credentials(su, broken)[2] == ({"password": "old-pw"}, CONFIG)
    assert mailbox(su, broken) == ("RECONNECT_REQUIRED", None, 2)  # the owner still reconnects it
    assert set(credentials(su, disconnected)) == {1}

    del expected[broken.mailbox_id]
    assert actions(apply=True) == expected  # repeatable
