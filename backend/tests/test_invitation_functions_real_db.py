"""Migration 0050 (I-62) on a Supabase-like PostgreSQL.

Migrations 0001-0050 are applied by a NOSUPERUSER CREATEROLE BYPASSRLS login that
owns the tables (tests/support/real_pg.py, supabase_like=True), and the app acts
as that login with SET LOCAL ROLE app_api, as production does. Proves that the
invitation commands now succeed through the SECURITY DEFINER functions (not the
TeamService fallback), that tenant and role checks hold, and that 0050 keeps
owner / security mode / search_path / grants and can be re-applied."""

# ruff: noqa: E402, E501
from __future__ import annotations

import hashlib
import uuid

import pytest

pytest.importorskip("pgserver")
psycopg = pytest.importorskip("psycopg")

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.db.context import set_transaction_context
from app.modules.notifications.transports import DeliveryResult
from app.modules.team.schemas import InvitationAcceptIn, InvitationCreateIn
from app.modules.team.service import TeamService
from tests.support.real_pg import MIGRATOR, apply_range, as_user, throwaway_database
from tests.support.real_seed import _insert

pytestmark = pytest.mark.filterwarnings("ignore")

CREATE = "public.app_create_workspace_invitation(text, text, text, timestamptz)"
ACCEPT = "public.app_accept_workspace_invitation(text)"
REVOKE = "public.app_revoke_workspace_invitation(uuid)"


@pytest.fixture(scope="module")
def uri():
    with throwaway_database(supabase_like=True) as value:
        yield value


@pytest.fixture(scope="module")
def login_uri(uri):
    return as_user(uri, MIGRATOR)


@pytest.fixture(scope="module")
def session_factory(login_uri):
    engine = create_engine("postgresql+psycopg://" + login_uri.split("://", 1)[1], future=True)
    yield sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)
    engine.dispose()


@pytest.fixture()
def su(uri):
    conn = psycopg.connect(uri, autocommit=True)
    yield conn
    conn.close()


@pytest.fixture()
def app(login_uri):
    conn = psycopg.connect(login_uri)
    yield conn
    conn.close()


def tenant(su):
    """A workspace with an OWNER and a MEMBER; returns (ws, owner, member)."""
    ws, owner, member = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    su.execute("SET session_replication_role = replica")
    _insert(su, "workspaces", id=ws, name="Acme")
    for user, role in ((owner, "OWNER"), (member, "MEMBER")):
        su.execute("INSERT INTO auth.users (id, email) VALUES (%s, %s)", [user, f"{user}@acme.com"])
        _insert(su, "profiles", id=user)
        _insert(su, "workspace_memberships", workspace_id=ws, user_id=user, role_code=role)
    su.execute("SET session_replication_role = origin")
    return ws, owner, member


def outsider(su, email):
    user = uuid.uuid4()
    su.execute("INSERT INTO auth.users (id, email) VALUES (%s, %s)", [user, email])
    su.execute("SET session_replication_role = replica")
    _insert(su, "profiles", id=user)
    su.execute("SET session_replication_role = origin")
    return user


def as_api(app, user, workspace=None):
    app.execute("SET LOCAL ROLE app_api")
    app.execute("SELECT set_config('app.user_id', %s, true)", [str(user)])
    if workspace is not None:
        app.execute("SELECT set_config('app.workspace_id', %s, true)", [str(workspace)])


def digest() -> str:
    return hashlib.sha256(uuid.uuid4().hex.encode()).hexdigest()


def create(app, user, ws, email, token_digest=None):
    with app.transaction():
        as_api(app, user, ws)
        return app.execute(
            "SELECT * FROM public.app_create_workspace_invitation(%s, 'MEMBER', %s, now() + interval '7 days')",
            [email, token_digest or digest()],
        ).fetchone()


def sqlstate_of(fn) -> str:
    with pytest.raises(psycopg.Error) as exc:
        fn()
    return exc.value.sqlstate


# --- the functions themselves --------------------------------------------------


def test_create_works_and_normalizes_email(app, su):
    ws, owner, _ = tenant(su)
    row = create(app, owner, ws, "  New.Person@Example.COM ")
    assert row[1] == ws and row[2] == owner and row[3] == "new.person@example.com" and row[5] == "PENDING"
    stored = su.execute(
        "SELECT invited_email, status, inviter_id FROM public.workspace_invitations WHERE id=%s", [row[0]]
    ).fetchone()
    assert stored == ("new.person@example.com", "PENDING", owner)
    audit = su.execute(
        "SELECT action, actor_id FROM public.audit_events WHERE target_id=%s", [row[0]]
    ).fetchall()
    assert audit == [("invitation.created", owner)]


def test_create_again_replaces_the_pending_invitation(app, su):
    ws, owner, _ = tenant(su)
    first = create(app, owner, ws, "again@example.com")
    second = create(app, owner, ws, "again@example.com")
    rows = dict(su.execute(
        "SELECT id, status FROM public.workspace_invitations WHERE invited_email='again@example.com' AND workspace_id=%s", [ws]
    ).fetchall())
    assert rows == {first[0]: "REVOKED", second[0]: "PENDING"}


def test_create_for_an_active_member_is_a_conflict(app, su):
    ws, owner, member = tenant(su)
    assert sqlstate_of(lambda: create(app, owner, ws, f"{member}@acme.com")) == "23505"


def test_create_by_a_non_owner_is_refused(app, su):
    ws, _, member = tenant(su)
    assert sqlstate_of(lambda: create(app, member, ws, "x@example.com")) == "42501"


def test_create_in_another_tenant_is_refused(app, su):
    ws_a, owner_a, _ = tenant(su)
    ws_b, _, _ = tenant(su)
    # owner of A claiming B's workspace context: not a member there.
    assert sqlstate_of(lambda: create(app, owner_a, ws_b, "x@example.com")) == "42501"
    assert su.execute("SELECT count(*) FROM public.workspace_invitations WHERE workspace_id=%s", [ws_b]).fetchone()[0] == 0


def test_create_rejects_owner_role_and_bad_email(app, su):
    ws, owner, _ = tenant(su)

    def owner_role():
        with app.transaction():
            as_api(app, owner, ws)
            app.execute(
                "SELECT * FROM public.app_create_workspace_invitation('o@example.com', 'OWNER', %s, now() + interval '7 days')",
                [digest()],
            )

    assert sqlstate_of(owner_role) == "22023"
    assert sqlstate_of(lambda: create(app, owner, ws, "   ")) == "22023"


def test_revoke_works_and_is_tenant_scoped(app, su):
    ws_a, owner_a, member_a = tenant(su)
    ws_b, owner_b, _ = tenant(su)
    inv_b = create(app, owner_b, ws_b, "b-invitee@example.com")[0]

    with app.transaction():
        as_api(app, owner_a, ws_a)
        assert app.execute(f"SELECT {REVOKE.split('(')[0]}(%s)", [inv_b]).fetchone()[0] is False
    assert su.execute("SELECT status FROM public.workspace_invitations WHERE id=%s", [inv_b]).fetchone()[0] == "PENDING"

    inv_a = create(app, owner_a, ws_a, "a-invitee@example.com")[0]

    def by_member():
        with app.transaction():
            as_api(app, member_a, ws_a)
            app.execute(f"SELECT {REVOKE.split('(')[0]}(%s)", [inv_a])

    assert sqlstate_of(by_member) == "42501"
    with app.transaction():
        as_api(app, owner_a, ws_a)
        assert app.execute(f"SELECT {REVOKE.split('(')[0]}(%s)", [inv_a]).fetchone()[0] is True
    assert su.execute("SELECT status FROM public.workspace_invitations WHERE id=%s", [inv_a]).fetchone()[0] == "REVOKED"


def accept(app, user, token_digest):
    with app.transaction():
        as_api(app, user)
        return app.execute(f"SELECT * FROM {ACCEPT.split('(')[0]}(%s)", [token_digest]).fetchone()


def test_accept_works_for_the_invited_email_only(app, su):
    ws, owner, _ = tenant(su)
    invitee = outsider(su, f"invitee-{uuid.uuid4().hex[:6]}@example.com")
    stranger = outsider(su, f"stranger-{uuid.uuid4().hex[:6]}@example.com")
    email = su.execute("SELECT email FROM auth.users WHERE id=%s", [invitee]).fetchone()[0]
    d = digest()
    inv = create(app, owner, ws, email, d)[0]

    assert sqlstate_of(lambda: accept(app, stranger, d)) == "42501"

    row = accept(app, invitee, d)
    assert row[0] == ws and row[2] == "MEMBER" and row[3] == "Acme"
    member = su.execute(
        "SELECT id, role_code, status FROM public.workspace_memberships WHERE workspace_id=%s AND user_id=%s", [ws, invitee]
    ).fetchone()
    assert member == (row[1], "MEMBER", "ACTIVE")
    assert su.execute("SELECT status, accepted_membership_id FROM public.workspace_invitations WHERE id=%s", [inv]).fetchone() == ("ACCEPTED", row[1])
    assert su.execute("SELECT count(*) FROM public.audit_events WHERE action='invitation.accepted' AND target_id=%s", [row[1]]).fetchone()[0] == 1

    assert sqlstate_of(lambda: accept(app, invitee, d)) == "22023"  # no longer pending
    assert sqlstate_of(lambda: accept(app, invitee, digest())) == "02000"  # unknown token


def test_accept_reactivates_a_revoked_membership(app, su):
    ws, owner, member = tenant(su)
    su.execute("SET session_replication_role = replica")
    su.execute(
        "UPDATE public.workspace_memberships SET status='REVOKED', revoked_at=now() WHERE workspace_id=%s AND user_id=%s",
        [ws, member],
    )
    su.execute("SET session_replication_role = origin")
    d = digest()
    create(app, owner, ws, f"{member}@acme.com", d)
    row = accept(app, member, d)
    assert su.execute("SELECT id, status FROM public.workspace_memberships WHERE workspace_id=%s AND user_id=%s", [ws, member]).fetchone() == (row[1], "ACTIVE")


# --- through TeamService: the function path, never the fallback ----------------


class NoFallback:
    """Any rollback means the function failed and the fallback ran."""

    def __init__(self, session):
        self.session = session

    def __call__(self):
        raise AssertionError("TeamService fell back to direct SQL")


def api_session(session_factory, ws, user):
    session = session_factory()
    session.execute(text("SET LOCAL ROLE app_api"))
    set_transaction_context(session, user_id=user, workspace_id=ws)
    return session


class Sent:
    def send(self, message, *, idempotency_key):
        return DeliveryResult(status="sent", http_status=200)


def test_service_create_revoke_accept_use_the_functions(session_factory, su, app, monkeypatch):
    ws, owner, _ = tenant(su)
    invitee = outsider(su, f"svc-{uuid.uuid4().hex[:6]}@example.com")
    email = su.execute("SELECT email FROM auth.users WHERE id=%s", [invitee]).fetchone()[0]

    session = api_session(session_factory, ws, owner)
    monkeypatch.setattr(session, "rollback", NoFallback(session))
    monkeypatch.setattr(TeamService, "_create_invitation_direct", lambda *a, **k: (_ for _ in ()).throw(AssertionError("direct path used")))
    out = TeamService(session, email_provider=Sent()).create_invitation(
        workspace_id=ws, inviter_id=owner,
        payload=InvitationCreateIn(email=email, role_code="MANAGER"),
        base_url="https://app.example.com", inviter_email="owner@acme.com",
    )
    session.commit()
    session.close()
    assert out.email_delivery == "sent"

    # a second invitation to revoke through the service
    session = api_session(session_factory, ws, owner)
    monkeypatch.setattr(session, "rollback", NoFallback(session))
    other = create(app, owner, ws, f"revoke-me-{uuid.uuid4().hex[:6]}@example.com")[0]
    assert TeamService(session).revoke_invitation(ws, owner, other) is True
    session.commit()
    session.close()

    # accept the first one as the invitee (the service needs the raw token)
    token_digest = su.execute("SELECT token_digest FROM public.workspace_invitations WHERE id=%s", [out.id]).fetchone()[0]
    raw_token = "t" * 20

    session = session_factory()
    session.execute(text("SET LOCAL ROLE app_api"))
    session.execute(text("SELECT set_config('app.user_id', :u, true)"), {"u": str(invitee)})
    monkeypatch.setattr(session, "rollback", NoFallback(session))
    monkeypatch.setattr("app.modules.team.service.hash_token", lambda _t: token_digest)
    result = TeamService(session).accept_invitation(
        actor_id=invitee, actor_email=email, payload=InvitationAcceptIn(token=raw_token)
    )
    session.commit()
    session.close()
    assert result.workspace_id == ws and result.role_code == "MANAGER" and result.workspace_name == "Acme"


# --- the migration's own guarantees --------------------------------------------


def _meta(su, sig):
    return su.execute(
        "SELECT pg_get_userbyid(proowner), prosecdef, proconfig, proacl::text FROM pg_proc WHERE oid = %s::regprocedure",
        [sig],
    ).fetchone()


def test_0050_keeps_owner_security_mode_search_path_and_grants(su):
    for sig in (CREATE, ACCEPT):
        owner, secdef, config, acl = _meta(su, sig)
        assert owner == MIGRATOR  # production-like owner (see real_pg.py)
        assert secdef is True
        assert config == ['search_path=""']
        assert acl == f"{{{MIGRATOR}=X/{MIGRATOR},app_api=X/{MIGRATOR}}}"
        src = su.execute("SELECT prosrc FROM pg_proc WHERE oid=%s::regprocedure", [sig]).fetchone()[0]
        assert "pg_catalog.trim(" not in src


def test_0050_can_be_reapplied(uri, su):
    before = [_meta(su, s) for s in (CREATE, ACCEPT)]
    apply_range(as_user(uri, MIGRATOR), 50, 50)
    assert [_meta(su, s) for s in (CREATE, ACCEPT)] == before


def test_0050_replaces_functions_owned_by_the_intended_owner(uri, su):
    """Where 0018's ALTER OWNER did take effect (app_foundation_reader), the
    migration user borrows that role for the transaction only, and the owner
    stays app_foundation_reader."""
    for sig in (CREATE, ACCEPT):
        su.execute(f"ALTER FUNCTION {sig} OWNER TO app_foundation_reader")
    # After 0018 the migration user can no longer act as app_foundation_reader.
    assert su.execute(
        "SELECT pg_has_role(%s, 'app_foundation_reader', 'USAGE')", [MIGRATOR]
    ).fetchone()[0] is False
    try:
        apply_range(as_user(uri, MIGRATOR), 50, 50)
        for sig in (CREATE, ACCEPT):
            assert _meta(su, sig)[0] == "app_foundation_reader"
        member = su.execute(
            "SELECT pg_has_role(%s, 'app_foundation_reader', 'USAGE')", [MIGRATOR]
        ).fetchone()[0]
        assert member is False  # the temporary membership was given back
    finally:
        for sig in (CREATE, ACCEPT):
            su.execute(f"ALTER FUNCTION {sig} OWNER TO {MIGRATOR}")
