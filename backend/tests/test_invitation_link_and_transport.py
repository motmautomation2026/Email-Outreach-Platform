"""I-55 stop-gap / I-56: the invite link host comes from configuration, never from
an untrusted Origin header; the platform email stub keeps no URLs outside tests
and never logs the recipient address."""

from __future__ import annotations

import logging
import uuid
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from app.api.deps import WorkspaceContext
from app.api.v1 import team as team_routes
from app.core.auth import AuthenticatedPrincipal
from app.modules.notifications import transports
from app.modules.notifications.transports import (
    PlatformTransactionalEmailTransport,
    TransactionalEmailMessage,
)
from app.modules.team.schemas import InvitationCreateIn

ALLOWED = ["https://app.example.com", "https://staging.example.com"]
CTX = WorkspaceContext(
    workspace_id=uuid.uuid4(), user_id=uuid.uuid4(), role_code="OWNER"
)
PRINCIPAL = AuthenticatedPrincipal(user_id=CTX.user_id, email="owner@example.com")


def _request(origin: str | None) -> Request:
    headers = [(b"origin", origin.encode())] if origin else []
    return Request({"type": "http", "method": "POST", "headers": headers})


@pytest.fixture
def captured(monkeypatch):
    seen: dict[str, str] = {}

    class FakeTeamService:
        def __init__(self, db):
            pass

        def create_invitation(self, *, base_url, inviter_email, **_):
            seen["base_url"] = base_url
            seen["inviter_email"] = inviter_email

        def resend_invitation(self, *, base_url, inviter_email, **_):
            seen["base_url"] = base_url
            seen["inviter_email"] = inviter_email

    monkeypatch.setattr(team_routes, "TeamService", FakeTeamService)
    monkeypatch.setattr(
        team_routes, "get_settings", lambda: SimpleNamespace(cors_origins=ALLOWED)
    )
    return seen


def _create(origin):
    team_routes.create_workspace_invitation(
        payload=InvitationCreateIn(email="a@example.com", role_code="MEMBER"),
        request=_request(origin),
        context=CTX,
        principal=PRINCIPAL,
        db=None,
    )


def _resend(origin):
    team_routes.resend_workspace_invitation(
        invitation_id=uuid.uuid4(),
        request=_request(origin),
        context=CTX,
        principal=PRINCIPAL,
        db=None,
    )


@pytest.mark.parametrize("call", [_create, _resend])
def test_allowed_origin_is_used(captured, call):
    call("https://staging.example.com")
    assert captured["base_url"] == "https://staging.example.com"


@pytest.mark.parametrize("call", [_create, _resend])
def test_inviter_email_comes_from_the_verified_principal(captured, call):
    call(None)
    assert captured["inviter_email"] == "owner@example.com"


@pytest.mark.parametrize("call", [_create, _resend])
@pytest.mark.parametrize(
    "origin",
    [None, "https://evil.example", "https://app.example.com.evil.example", "*"],
)
def test_missing_or_foreign_origin_falls_back_to_configured(captured, call, origin):
    call(origin)
    assert captured["base_url"] == "https://app.example.com"


def test_wildcard_entry_is_never_used_as_link_host(captured, monkeypatch):
    monkeypatch.setattr(
        team_routes,
        "get_settings",
        lambda: SimpleNamespace(cors_origins=["*", "http://localhost:3000"]),
    )
    _create("https://evil.example")
    assert captured["base_url"] == "http://localhost:3000"


def _message() -> TransactionalEmailMessage:
    return TransactionalEmailMessage(
        to_email="invitee@example.com",
        subject="Invite",
        body_text="Accept: https://app.example.com/auth/accept-invite?token=secret",
        category="invitation",
    )


def test_stub_does_not_log_recipient_or_keep_message_outside_tests(
    monkeypatch, caplog
):
    monkeypatch.setattr(
        transports, "get_settings", lambda: SimpleNamespace(app_env="production")
    )
    PlatformTransactionalEmailTransport.clear_sent_messages()
    with caplog.at_level(logging.DEBUG, logger=transports.__name__):
        result = PlatformTransactionalEmailTransport().send(
            _message(), idempotency_key="invitation:x"
        )
        assert result.status == "not_configured"

    assert PlatformTransactionalEmailTransport.get_sent_messages() == []
    for record in caplog.records:
        dumped = str(record.__dict__)
        assert "invitee@example.com" not in dumped
        assert "token=secret" not in dumped


def test_stub_records_in_test_env(monkeypatch):
    monkeypatch.setattr(
        transports, "get_settings", lambda: SimpleNamespace(app_env="test")
    )
    PlatformTransactionalEmailTransport.clear_sent_messages()
    PlatformTransactionalEmailTransport().send(_message(), idempotency_key="k")
    sent = PlatformTransactionalEmailTransport.get_sent_messages()
    assert [m.to_email for m in sent] == [
        "invitee@example.com"
    ]
    PlatformTransactionalEmailTransport.clear_sent_messages()
