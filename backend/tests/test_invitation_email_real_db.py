"""ADR-0022 against a REAL PostgreSQL (pgserver), acting as the real `app_api` role.

Proves under real RLS and grants: the per-workspace cap count, the explicit
commit before the provider call, the re-entered scope (ADR-0016) and the
delivery audit insert. It also pins a reported defect in
app_create_workspace_invitation (see the last test). Nothing touches the
production-linked Supabase project and nothing is sent (fake provider)."""

# ruff: noqa: E402, E501
from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

pytest.importorskip("pgserver")
psycopg = pytest.importorskip("psycopg")

from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker

from app.core.errors import AppError
from app.db.context import set_transaction_context
from app.modules.notifications.transports import DeliveryResult
from app.modules.team.schemas import InvitationCreateIn
from app.modules.team.service import TeamService
from tests.support.real_pg import throwaway_database
from tests.support.real_seed import _insert

pytestmark = pytest.mark.filterwarnings("ignore")


@pytest.fixture(scope="module")
def uri():
    with throwaway_database() as value:
        conn = psycopg.connect(value, autocommit=True)
        # The harness stubs auth.users as (id); Supabase's has email, which the
        # invitation function reads.
        conn.execute("ALTER TABLE auth.users ADD COLUMN IF NOT EXISTS email text")
        conn.close()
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


def tenant(su) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    ws, owner, member = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    su.execute("SET session_replication_role = replica")
    _insert(su, "workspaces", id=ws, name="Acme <b>Workspace</b>")
    for user, role, email in ((owner, "OWNER", f"owner-{owner}@acme.com"), (member, "MEMBER", f"member-{member}@acme.com")):
        su.execute("INSERT INTO auth.users (id, email) VALUES (%s, %s)", [user, email])
        _insert(su, "profiles", id=user)
        _insert(su, "workspace_memberships", workspace_id=ws, user_id=user, role_code=role)
    su.execute("SET session_replication_role = origin")
    return ws, owner, member


def api_session(session_factory, ws, user):
    session = session_factory()
    session.execute(text("SET LOCAL ROLE app_api"))
    set_transaction_context(session, user_id=user, workspace_id=ws)
    return session


class CheckingProvider:
    """Asserts, at the moment of the send, that the invitation is committed and
    the request holds no open transaction."""

    def __init__(self, su, session, result: DeliveryResult) -> None:
        self.su, self.session, self.result = su, session, result
        self.checks: list[tuple[bool, int]] = []

    def send(self, message, *, idempotency_key):
        invitation_id = idempotency_key.split(":", 1)[1]
        visible = self.su.execute(
            "SELECT count(*) FROM public.workspace_invitations WHERE id = %s", [invitation_id]
        ).fetchone()[0]
        self.checks.append((self.session.in_transaction(), visible))
        return self.result


def create(session, provider, ws, owner, email):
    return TeamService(session, email_provider=provider).create_invitation(
        workspace_id=ws,
        inviter_id=owner,
        payload=InvitationCreateIn(email=email, role_code="MEMBER"),
        base_url="https://app.example.com",
        inviter_email="owner@acme.com",
    )


def audits(su, invitation_id):
    return su.execute(
        "SELECT action, actor_id, after_state FROM public.audit_events WHERE target_id = %s ORDER BY recorded_at, action",
        [invitation_id],
    ).fetchall()


def test_sent_commits_before_send_and_audits_in_reentered_scope(session_factory, su):
    ws, owner, _ = tenant(su)
    session = api_session(session_factory, ws, owner)
    provider = CheckingProvider(su, session, DeliveryResult(status="sent", http_status=200))
    try:
        out = create(session, provider, ws, owner, "new-sent@example.com")
        session.commit()  # what get_db does when the request ends
    finally:
        session.close()

    assert out.email_delivery == "sent" and out.invite_url is None
    assert provider.checks == [(False, 1)]  # no open transaction; row already committed
    rows = audits(su, out.id)
    assert [r[0] for r in rows] == ["invitation.created", "invitation.email_sent"]
    sent = rows[1]
    assert sent[1] == owner  # written as app_api for the inviting user (RLS policy)
    assert sent[2] == {"http_status": 200}


def test_failed_send_keeps_invitation_and_audits_category_only(session_factory, su):
    ws, owner, _ = tenant(su)
    session = api_session(session_factory, ws, owner)
    provider = CheckingProvider(su, session, DeliveryResult(status="failed", error_category="timeout"))
    try:
        out = create(session, provider, ws, owner, "new-failed@example.com")
        session.commit()
    finally:
        session.close()

    assert out.email_delivery == "failed" and out.invite_url
    status = su.execute("SELECT status FROM public.workspace_invitations WHERE id=%s", [out.id]).fetchone()[0]
    assert status == "PENDING"
    action, _, state = audits(su, out.id)[-1]
    assert action == "invitation.email_failed"
    assert state == {"error_category": "timeout", "http_status": None}
    token = out.invite_url.split("token=")[1]
    assert token not in str(audits(su, out.id))


def seed_recent(su, ws, owner, n, hours_ago):
    created = datetime.now(UTC) - timedelta(hours=hours_ago)
    for _ in range(n):
        su.execute(
            "INSERT INTO public.workspace_invitations (workspace_id, inviter_id, invited_email, role_code, token_digest, status, expires_at, created_at, revoked_at) "
            "VALUES (%s, %s, %s, 'MEMBER', %s, 'REVOKED', %s, %s, %s)",
            [ws, owner, f"seed-{uuid.uuid4().hex[:8]}@example.com", uuid.uuid4().hex + uuid.uuid4().hex, created + timedelta(days=7), created, created],
        )


def test_cap_counts_under_rls_and_refuses_the_21st(session_factory, su):
    ws, owner, _ = tenant(su)
    seed_recent(su, ws, owner, 20, hours_ago=1)
    seed_recent(su, ws, owner, 5, hours_ago=30)  # outside the window
    session = api_session(session_factory, ws, owner)
    try:
        with pytest.raises(AppError) as exc:
            create(session, CheckingProvider(su, session, DeliveryResult(status="sent", http_status=200)), ws, owner, "over-cap@example.com")
        session.rollback()
    finally:
        session.close()
    assert exc.value.status_code == 429
    assert exc.value.code == "invitation_daily_limit"
    assert su.execute("SELECT count(*) FROM public.workspace_invitations WHERE invited_email='over-cap@example.com'").fetchone()[0] == 0


def test_cap_allows_the_20th(session_factory, su):
    ws, owner, _ = tenant(su)
    seed_recent(su, ws, owner, 19, hours_ago=1)
    session = api_session(session_factory, ws, owner)
    try:
        out = create(session, CheckingProvider(su, session, DeliveryResult(status="sent", http_status=200)), ws, owner, "twentieth@example.com")
        session.commit()
    finally:
        session.close()
    assert out.email_delivery == "sent"


def test_inviting_an_active_member_is_409(session_factory, su):
    ws, owner, member = tenant(su)
    member_email = su.execute("SELECT email FROM auth.users WHERE id=%s", [member]).fetchone()[0]
    session = api_session(session_factory, ws, owner)
    provider = CheckingProvider(su, session, DeliveryResult(status="sent", http_status=200))
    try:
        with pytest.raises(AppError) as exc:
            create(session, provider, ws, owner, member_email)
        session.rollback()
    finally:
        session.close()
    assert exc.value.status_code == 409
    assert provider.checks == []
    assert su.execute("SELECT count(*) FROM public.workspace_invitations WHERE invited_email=%s", [member_email]).fetchone()[0] == 0


def test_non_owner_is_refused_by_the_function(session_factory, su):
    ws, _, member = tenant(su)
    session = api_session(session_factory, ws, member)
    try:
        with pytest.raises(AppError) as exc:
            create(session, CheckingProvider(su, session, DeliveryResult(status="sent", http_status=200)), ws, member, "x-by-member@example.com")
        session.rollback()
    finally:
        session.close()
    assert exc.value.status_code == 403


def test_db_function_is_broken_so_the_direct_path_creates_invitations(session_factory, su):
    """Pins a reported defect: migration 0018's app_create_workspace_invitation
    calls pg_catalog.trim(), which does not exist, so it fails on every Postgres
    and TeamService falls back to direct SQL (as the connection's login role).
    When a fix migration lands, this test must flip and the fallback can go."""
    ws, owner, _ = tenant(su)
    session = api_session(session_factory, ws, owner)
    try:
        with pytest.raises(DBAPIError) as exc:
            session.execute(
                text(
                    "SELECT * FROM public.app_create_workspace_invitation("
                    "'probe@example.com', 'MEMBER', :d, now() + interval '7 days')"
                ),
                {"d": uuid.uuid4().hex + uuid.uuid4().hex},
            )
        session.rollback()
    finally:
        session.close()
    assert "pg_catalog.trim" in str(exc.value) or "app_has_permission" in str(exc.value)
