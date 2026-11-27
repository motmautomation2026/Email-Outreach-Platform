"""I-64: GET /api/v1/invitations/verify on a Supabase-like PostgreSQL, as production runs it.

The route is public (the invitee may be signed out), so it runs under the real
`get_db`: the backend's login role (MIGRATOR, a NOSUPERUSER BYPASSRLS table owner like
Supabase's `postgres`) with SET LOCAL ROLE app_api and NO app.user_id/workspace_id.
`app_api` may not read workspace_invitations.token_digest (0002 column grant) and its
RLS policy needs a workspace context, so the lookup must go through the SECURITY
DEFINER function from 0051. Also covers the full invitation path (create -> verify ->
accept -> member) and that Supabase client roles cannot execute the function.
Nothing touches the production-linked Supabase project and nothing is sent."""

# ruff: noqa: E402, E501
from __future__ import annotations

import hashlib
import secrets
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest

pytest.importorskip("pgserver")
psycopg = pytest.importorskip("psycopg")

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.api.deps import get_verified_principal
from app.core.auth import AuthenticatedPrincipal
from app.db.context import set_transaction_context
from app.main import app
from app.modules.notifications.transports import DeliveryResult
from app.modules.team.schemas import InvitationCreateIn
from app.modules.team.service import TeamService
from tests.support.real_pg import MIGRATOR, apply_range, as_user, throwaway_database
from tests.support.real_seed import _insert

pytestmark = pytest.mark.filterwarnings("ignore")

VERIFY_FN = "public.app_verify_workspace_invitation(text)"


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


@pytest.fixture()
def client(session_factory, monkeypatch):
    """The real app and the real get_db; only the session's engine points at the mimic."""

    @contextmanager
    def mimic_session_scope(_settings):
        session = session_factory()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    monkeypatch.setattr("app.api.deps.session_scope", mimic_session_scope)
    test_client = TestClient(app)
    yield test_client
    app.dependency_overrides.clear()


def tenant(su, name="Acme Workspace"):
    ws, owner = uuid.uuid4(), uuid.uuid4()
    su.execute("SET session_replication_role = replica")
    _insert(su, "workspaces", id=ws, name=name)
    su.execute("INSERT INTO auth.users (id, email) VALUES (%s, %s)", [owner, f"owner-{owner}@acme.com"])
    _insert(su, "profiles", id=owner)
    membership = uuid.uuid4()
    _insert(su, "workspace_memberships", id=membership, workspace_id=ws, user_id=owner, role_code="OWNER")
    su.execute("SET session_replication_role = origin")
    return ws, owner, membership


def seed_invitation(su, ws, owner, *, status="PENDING", expired=False, accepted_membership=None):
    """Insert an invitation directly; returns its raw token."""
    token = secrets.token_urlsafe(32)
    created = datetime.now(UTC) - timedelta(days=10)
    expires = created + timedelta(days=7) if expired else datetime.now(UTC) + timedelta(days=7)
    su.execute("SET session_replication_role = replica")
    _insert(
        su,
        "workspace_invitations",
        workspace_id=ws,
        inviter_id=owner,
        invited_email=f"invitee-{uuid.uuid4().hex[:8]}@example.com",
        role_code="MEMBER",
        token_digest=hashlib.sha256(token.encode()).hexdigest(),
        status=status,
        expires_at=expires,
        created_at=created,
        revoked_at=created + timedelta(hours=1) if status == "REVOKED" else None,
        accepted_membership_id=accepted_membership if status == "ACCEPTED" else None,
        accepted_at=created + timedelta(hours=1) if status == "ACCEPTED" else None,
    )
    su.execute("SET session_replication_role = origin")
    return token


def verify(client, token):
    return client.get("/api/v1/invitations/verify", params={"token": token})


# --- I-64 regression: the public route under the exact runtime role ------------------


def test_service_verify_as_app_api_without_context(session_factory, su):
    """What get_db sets up for a signed-out visitor: SET LOCAL ROLE app_api, no GUCs.
    Before 0051 this raised InsufficientPrivilege (permission denied for table
    workspace_invitations)."""
    ws, owner, _ = tenant(su)
    token = seed_invitation(su, ws, owner)
    session = session_factory()
    try:
        session.execute(text("SET LOCAL ROLE app_api"))
        assert session.execute(text("SELECT current_user")).scalar() == "app_api"
        assert session.execute(text("SELECT current_setting('app.user_id', true)")).scalar() in (None, "")
        out = TeamService(session).verify_invitation_token(token)
    finally:
        session.rollback()
        session.close()
    assert out.workspace_name == "Acme Workspace"
    assert out.role_code == "MEMBER"
    assert out.invited_email.startswith("invitee-")


def test_verify_route_pending_returns_200_and_only_display_fields(client, su):
    ws, owner, _ = tenant(su, name="Globex <b>Co</b>")
    token = seed_invitation(su, ws, owner)
    resp = verify(client, token)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert set(body) == {"workspace_name", "invited_email", "role_code", "expires_at"}
    assert body["workspace_name"] == "Globex <b>Co</b>"
    assert body["role_code"] == "MEMBER"


@pytest.mark.parametrize(
    ("kind", "status", "code", "message"),
    [
        ("unknown", 404, "not_found", "Invitation not found"),
        ("expired_pending", 410, "expired_invitation", "Invitation has expired"),
        ("expired_status", 410, "invalid_invitation", "Invitation is expired"),
        ("revoked", 410, "invalid_invitation", "Invitation is revoked"),
        ("accepted", 410, "invalid_invitation", "Invitation is accepted"),
    ],
)
def test_verify_route_refusals_keep_api_behaviour(client, su, kind, status, code, message):
    ws, owner, membership = tenant(su)
    token = {
        "unknown": lambda: secrets.token_urlsafe(32),
        "expired_pending": lambda: seed_invitation(su, ws, owner, expired=True),
        "expired_status": lambda: seed_invitation(su, ws, owner, status="EXPIRED", expired=True),
        "revoked": lambda: seed_invitation(su, ws, owner, status="REVOKED"),
        "accepted": lambda: seed_invitation(su, ws, owner, status="ACCEPTED", accepted_membership=membership),
    }[kind]()
    resp = verify(client, token)
    assert resp.status_code == status, resp.text
    assert resp.json()["error"]["code"] == code
    assert resp.json()["error"]["message"] == message


def test_verify_does_not_change_the_invitation(client, su):
    ws, owner, _ = tenant(su)
    token = seed_invitation(su, ws, owner, expired=True)
    digest = hashlib.sha256(token.encode()).hexdigest()
    before = su.execute("SELECT status, version, updated_at FROM public.workspace_invitations WHERE token_digest=%s", [digest]).fetchone()
    assert verify(client, token).status_code == 410
    after = su.execute("SELECT status, version, updated_at FROM public.workspace_invitations WHERE token_digest=%s", [digest]).fetchone()
    assert before == after


# --- 0051 privileges -------------------------------------------------------------------


@pytest.mark.parametrize("role", ["anon", "authenticated", "service_role", "PUBLIC"])
def test_client_roles_cannot_execute_verify_function(uri, su, role):
    if role == "PUBLIC":
        acl = su.execute(
            "SELECT count(*) FROM aclexplode((SELECT coalesce(proacl, acldefault('f', proowner)) FROM pg_proc WHERE oid = %s::regprocedure)) WHERE grantee = 0",
            [VERIFY_FN],
        ).fetchone()[0]
        assert acl == 0
        return
    assert su.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE')", [role, VERIFY_FN]).fetchone()[0] is False
    su.execute(f"GRANT {role} TO {MIGRATOR}")  # so the mimic login can SET ROLE to it
    try:
        with psycopg.connect(as_user(uri, MIGRATOR)) as conn:
            conn.execute(f"SET ROLE {role}")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("SELECT * FROM public.app_verify_workspace_invitation(%s)", ["0" * 64])
    finally:
        su.execute(f"REVOKE {role} FROM {MIGRATOR}")


def test_only_app_api_can_execute_and_function_shape(su):
    row = su.execute(
        "SELECT p.prosecdef, p.proconfig, p.provolatile, pg_get_userbyid(p.proowner), "
        "pg_get_function_result(p.oid) FROM pg_proc p WHERE p.oid = %s::regprocedure",
        [VERIFY_FN],
    ).fetchone()
    secdef, config, volatile, owner, result = row
    assert secdef is True
    assert config == ['search_path=""']
    assert volatile == "s"
    assert owner == "app_foundation_reader"  # isolated owner, not the BYPASSRLS login
    assert "token_digest" not in result and "workspace_id" not in result
    grantees = {
        r[0]
        for r in su.execute(
            "SELECT DISTINCT pg_get_userbyid(a.grantee) FROM pg_proc p, aclexplode(p.proacl) a "
            "WHERE p.oid = %s::regprocedure AND a.privilege_type = 'EXECUTE' AND a.grantee <> p.proowner",
            [VERIFY_FN],
        ).fetchall()
    }
    assert grantees == {"app_api"}
    for role in ("app_worker_general", "app_worker_send", "app_scheduler", "app_connection"):
        assert su.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE')", [role, VERIFY_FN]).fetchone()[0] is False


def test_0049_postconditions_still_hold_after_0051(uri, su):
    exposed = su.execute(
        "SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
        "CROSS JOIN (VALUES ('anon'), ('authenticated'), ('service_role')) c(r) "
        "WHERE n.nspname = 'public' AND p.proname LIKE 'app\\_%%' AND has_function_privilege(c.r, p.oid, 'EXECUTE')"
    ).fetchone()[0]
    assert exposed == 0
    public = su.execute(
        "SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
        "WHERE n.nspname = 'public' AND p.proname LIKE 'app\\_%%' AND EXISTS ("
        "SELECT 1 FROM aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) a WHERE a.grantee = 0)"
    ).fetchone()[0]
    assert public == 0
    # Default privileges from 0049 are intact: a new function by the migration role is
    # executable by nobody but its owner.
    with psycopg.connect(as_user(uri, MIGRATOR)) as conn:
        conn.execute("CREATE FUNCTION public.t0051_probe() RETURNS int LANGUAGE sql AS 'SELECT 1'")
        for role in ("anon", "authenticated", "service_role", "app_api"):
            assert conn.execute("SELECT has_function_privilege(%s, 'public.t0051_probe()', 'EXECUTE')", [role]).fetchone()[0] is False
        conn.rollback()



def test_owner_stays_isolated_and_borrowed_rights_are_returned(su):
    role = su.execute(
        "SELECT rolcanlogin, rolbypassrls, rolsuper FROM pg_roles WHERE rolname = 'app_foundation_reader'"
    ).fetchone()
    assert role == (False, False, False)
    assert su.execute("SELECT pg_has_role('app_api', 'app_foundation_reader', 'MEMBER')").fetchone()[0] is False
    assert su.execute(f"SELECT pg_has_role('{MIGRATOR}', 'app_foundation_reader', 'USAGE')").fetchone()[0] is False
    assert su.execute("SELECT has_schema_privilege('app_foundation_reader', 'public', 'CREATE')").fetchone()[0] is False
    # Its new read is SELECT only, on the columns the function needs.
    for privilege in ("INSERT", "UPDATE"):
        assert su.execute(
            "SELECT has_any_column_privilege('app_foundation_reader', 'public.workspace_invitations', %s)", [privilege]
        ).fetchone()[0] is False
    assert su.execute(
        "SELECT has_table_privilege('app_foundation_reader', 'public.workspace_invitations', 'DELETE')"
    ).fetchone()[0] is False
    for column in ("inviter_id", "accepted_membership_id"):
        assert su.execute(
            "SELECT has_column_privilege('app_foundation_reader', 'public.workspace_invitations', %s, 'SELECT')", [column]
        ).fetchone()[0] is False


def test_0051_can_be_reapplied(uri, client, su):
    apply_range(as_user(uri, MIGRATOR), 51, 51)
    ws, owner, _ = tenant(su)
    assert verify(client, seed_invitation(su, ws, owner)).status_code == 200
    assert su.execute("SELECT has_function_privilege('anon', %s, 'EXECUTE')", [VERIFY_FN]).fetchone()[0] is False

# --- End to end: create -> verify -> accept -> member ----------------------------------


class FailedProvider:
    """No email is sent; a failed delivery makes the API return the invite link."""

    def send(self, message, *, idempotency_key):
        return DeliveryResult(status="failed", error_category="timeout")


def test_end_to_end_create_verify_accept(client, session_factory, su):
    ws, owner, _ = tenant(su, name="E2E Workspace")
    invitee = uuid.uuid4()
    email = f"e2e-{invitee.hex[:8]}@example.com"
    su.execute("INSERT INTO auth.users (id, email) VALUES (%s, %s)", [invitee, email])

    session = session_factory()
    try:
        session.execute(text("SET LOCAL ROLE app_api"))
        set_transaction_context(session, user_id=owner, workspace_id=ws)
        created = TeamService(session, email_provider=FailedProvider()).create_invitation(
            workspace_id=ws,
            inviter_id=owner,
            payload=InvitationCreateIn(email=email, role_code="MANAGER"),
            base_url="https://app.example.com",
            inviter_email="owner@acme.com",
        )
        session.commit()
    finally:
        session.close()
    token = created.invite_url.split("token=")[1]

    verified = verify(client, token)  # signed out
    assert verified.status_code == 200, verified.text
    assert verified.json()["workspace_name"] == "E2E Workspace"
    assert verified.json()["invited_email"] == email
    assert verified.json()["role_code"] == "MANAGER"

    app.dependency_overrides[get_verified_principal] = lambda: AuthenticatedPrincipal(user_id=invitee, email=email)
    accepted = client.post("/api/v1/invitations/accept", json={"token": token}, headers={"Authorization": "Bearer x"})
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["workspace_id"] == str(ws)

    member = su.execute(
        "SELECT role_code, status FROM public.workspace_memberships WHERE workspace_id=%s AND user_id=%s", [ws, invitee]
    ).fetchone()
    assert member == ("MANAGER", "ACTIVE")
    assert su.execute(
        "SELECT status FROM public.workspace_invitations WHERE id=%s", [created.id]
    ).fetchone()[0] == "ACCEPTED"

    again = verify(client, token)
    assert again.status_code == 410
    assert again.json()["error"]["message"] == "Invitation is accepted"
