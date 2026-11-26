"""ADR-0022: invitation email delivery in TeamService (SQLite unit level).

A fake provider stands in for Resend; nothing touches the network. The real
Postgres role/RLS behaviour is covered in test_invitation_email_real_db.py."""

# ruff: noqa: E501, F811  (team_db is a fixture imported from test_team_domain)

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text

from app.core.errors import AppError
from app.modules.notifications.transports import (
    DeliveryResult,
    PlatformTransactionalEmailTransport,
    TransactionalEmailMessage,
)
from app.modules.team.invitation_email import build_invitation_email
from app.modules.team.schemas import InvitationCreateIn
from app.modules.team.service import TeamService
from tests.test_team_domain import add_membership, add_workspace, team_db  # noqa: F401

BASE = "https://app.example.com"


class FakeProvider:
    def __init__(self, result: DeliveryResult | Exception, session=None) -> None:
        self.result = result
        self.session = session
        self.calls: list[tuple[TransactionalEmailMessage, str]] = []
        self.open_transaction_during_send: list[bool] = []

    def send(self, message, *, idempotency_key):
        self.calls.append((message, idempotency_key))
        if self.session is not None:
            self.open_transaction_during_send.append(self.session.in_transaction())
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def _world(db, name="Acme Corp"):
    ws, owner = uuid.uuid4(), uuid.uuid4()
    add_workspace(db, ws, name=name)
    add_membership(db, ws, owner, "OWNER")
    db.commit()
    return ws, owner


def _create(db, provider, ws, owner, email="new@example.com", inviter_email="owner@acme.com"):
    return TeamService(db, email_provider=provider).create_invitation(
        workspace_id=ws,
        inviter_id=owner,
        payload=InvitationCreateIn(email=email, role_code="MEMBER"),
        base_url=BASE,
        inviter_email=inviter_email,
    )


def _audits(db, invite_id):
    return [
        (r["action"], json.loads(r["after_state"]) if r["after_state"] else None)
        for r in db.execute(
            text(
                "SELECT action, after_state FROM audit_events "
                "WHERE target_id = :id ORDER BY rowid"
            ),
            {"id": str(invite_id)},
        ).mappings()
    ]


def test_sent_hides_the_link_and_audits_email_sent(team_db):
    ws, owner = _world(team_db)
    provider = FakeProvider(DeliveryResult(status="sent", http_status=200), team_db)

    out = _create(team_db, provider, ws, owner)

    assert out.email_delivery == "sent"
    assert out.invite_url is None
    (message, key), = provider.calls
    assert key == f"invitation:{out.id}"
    assert message.to_email == "new@example.com"
    assert f"{BASE}/auth/accept-invite?token=" in message.body_text
    assert _audits(team_db, out.id)[-1] == ("invitation.email_sent", {"http_status": 200})


def test_send_happens_after_commit(team_db):
    ws, owner = _world(team_db)
    provider = FakeProvider(DeliveryResult(status="sent", http_status=200), team_db)
    _create(team_db, provider, ws, owner)
    assert provider.open_transaction_during_send == [False]


@pytest.mark.parametrize(
    "result",
    [
        DeliveryResult(status="failed", error_category="timeout"),
        DeliveryResult(status="failed", error_category="server_error", http_status=503),
        RuntimeError("adapter bug"),
    ],
)
def test_failed_send_keeps_invitation_and_returns_link(team_db, result):
    ws, owner = _world(team_db)
    out = _create(team_db, FakeProvider(result), ws, owner)

    assert out.email_delivery == "failed"
    assert out.invite_url and out.invite_url.startswith(f"{BASE}/auth/accept-invite?token=")
    row = team_db.execute(
        text("SELECT status FROM workspace_invitations WHERE id = :id"), {"id": str(out.id)}
    ).scalar()
    assert row == "PENDING"
    action, state = _audits(team_db, out.id)[-1]
    assert action == "invitation.email_failed"
    assert set(state) == {"error_category", "http_status"}


def test_none_provider_is_not_configured_with_link(team_db):
    ws, owner = _world(team_db)
    out = _create(team_db, PlatformTransactionalEmailTransport(), ws, owner)

    assert out.email_delivery == "not_configured"
    assert out.invite_url is not None
    assert _audits(team_db, out.id)[-1] == (
        "invitation.email_failed",
        {"error_category": "not_configured", "http_status": None},
    )


def test_audit_rows_never_hold_token_url_or_recipient(team_db):
    ws, owner = _world(team_db)
    out = _create(team_db, FakeProvider(DeliveryResult(status="failed", error_category="auth", http_status=401)), ws, owner)
    token = out.invite_url.split("token=")[1]
    for action, state in _audits(team_db, out.id):
        if action.startswith("invitation.email_"):
            dumped = json.dumps(state)
            assert token not in dumped
            assert "accept-invite" not in dumped
            assert "new@example.com" not in dumped


def test_resend_sends_again_with_the_new_invitations_key(team_db):
    ws, owner = _world(team_db)
    provider = FakeProvider(DeliveryResult(status="sent", http_status=200))
    first = _create(team_db, provider, ws, owner)

    second = TeamService(team_db, email_provider=provider).resend_invitation(
        workspace_id=ws,
        actor_id=owner,
        invitation_id=first.id,
        base_url=BASE,
        inviter_email="owner@acme.com",
    )

    assert second.id != first.id
    assert second.email_delivery == "sent" and second.invite_url is None
    assert [k for _, k in provider.calls] == [
        f"invitation:{first.id}",
        f"invitation:{second.id}",
    ]


def _seed_invites(db, ws, owner, n, age=timedelta(hours=1)):
    created = (datetime.now(UTC) - age).strftime("%Y-%m-%d %H:%M:%S")
    for i in range(n):
        db.execute(
            text(
                "INSERT INTO workspace_invitations (id, workspace_id, inviter_id, "
                "invited_email, role_code, token_digest, status, expires_at, created_at) "
                "VALUES (:id, :ws, :inv, :email, 'MEMBER', :d, 'REVOKED', :exp, :created)"
            ),
            {
                "id": str(uuid.uuid4()),
                "ws": str(ws),
                "inv": str(owner),
                "email": f"seed{i}-{age.total_seconds()}@example.com",
                "d": uuid.uuid4().hex,
                "exp": "2099-01-01 00:00:00",
                "created": created,
            },
        )
    db.commit()


def test_21st_invitation_in_24h_is_refused_before_anything_is_written(team_db):
    ws, owner = _world(team_db)
    _seed_invites(team_db, ws, owner, 20)
    provider = FakeProvider(DeliveryResult(status="sent", http_status=200))

    with pytest.raises(AppError) as exc:
        _create(team_db, provider, ws, owner)

    assert exc.value.status_code == 429
    assert exc.value.code == "invitation_daily_limit"
    assert "Daily invite limit reached (20)" in exc.value.message
    assert provider.calls == []
    count = team_db.execute(
        text("SELECT count(*) FROM workspace_invitations WHERE invited_email = 'new@example.com'")
    ).scalar()
    assert count == 0


def test_invitations_older_than_24h_do_not_count(team_db):
    ws, owner = _world(team_db)
    _seed_invites(team_db, ws, owner, 19)
    _seed_invites(team_db, ws, owner, 30, age=timedelta(hours=25))
    out = _create(team_db, FakeProvider(DeliveryResult(status="sent", http_status=200)), ws, owner)
    assert out.email_delivery == "sent"


def test_the_cap_is_per_workspace(team_db):
    ws, owner = _world(team_db)
    other_ws, other_owner = _world(team_db, name="Other")
    _seed_invites(team_db, other_ws, other_owner, 20)
    out = _create(team_db, FakeProvider(DeliveryResult(status="sent", http_status=200)), ws, owner)
    assert out.email_delivery == "sent"


def test_subject_uses_display_name_then_email(team_db):
    ws, owner = _world(team_db, name="Acme Corp")
    provider = FakeProvider(DeliveryResult(status="sent", http_status=200))
    _create(team_db, provider, ws, owner, inviter_email="owner@acme.com")
    assert provider.calls[-1][0].subject == "owner@acme.com invited you to join Acme Corp on Outly"

    team_db.execute(
        text("INSERT INTO profiles (id, display_name) VALUES (:id, 'Ann Owner')"),
        {"id": str(owner)},
    )
    team_db.commit()
    _create(team_db, provider, ws, owner, email="second@example.com")
    assert provider.calls[-1][0].subject == "Ann Owner invited you to join Acme Corp on Outly"


# --- email builder -------------------------------------------------------------


def _email(**overrides) -> TransactionalEmailMessage:
    args = {
        "to_email": "new@example.com",
        "inviter_label": "Ann",
        "workspace_name": "Acme",
        "role_code": "MANAGER",
        "invite_url": f"{BASE}/auth/accept-invite?token=tok_123",
    }
    args.update(overrides)
    return build_invitation_email(**args)


def test_builder_escapes_user_values_in_html():
    msg = _email(
        workspace_name='<script>alert("x")</script> & Co',
        inviter_label='Eve "<b>"',
    )
    assert "<script>" not in msg.body_html
    assert "&lt;script&gt;" in msg.body_html
    assert "&amp; Co" in msg.body_html
    assert "<b>" not in msg.body_html


def test_builder_content_has_role_expiry_button_and_no_pixel():
    msg = _email()
    for part in (msg.body_text, msg.body_html):
        assert "MANAGER" in part
        assert "7 days" in part
        assert f"{BASE}/auth/accept-invite?token=tok_123" in part
    assert "Accept invitation" in msg.body_html
    assert "<img" not in msg.body_html.lower()
    assert msg.category == "invitation"
    assert msg.subject == "Ann invited you to join Acme on Outly"


def test_builder_subject_is_single_line_and_bounded():
    msg = _email(workspace_name="Acme\r\nBcc: evil@example.com" + "x" * 500, inviter_label="A\nB")
    assert "\n" not in msg.subject and "\r" not in msg.subject
    assert len(msg.subject) <= 200


def test_service_link_uses_the_i56_host(team_db):
    ws, owner = _world(team_db)
    provider = FakeProvider(DeliveryResult(status="sent", http_status=200))
    TeamService(team_db, email_provider=provider).create_invitation(
        workspace_id=ws,
        inviter_id=owner,
        payload=InvitationCreateIn(email="new@example.com", role_code="MEMBER"),
        base_url="https://configured.example.com",
        inviter_email=None,
    )
    msg = provider.calls[0][0]
    assert "https://configured.example.com/auth/accept-invite?token=" in msg.body_html
    assert msg.subject.endswith("invited you to join Acme Corp on Outly")
