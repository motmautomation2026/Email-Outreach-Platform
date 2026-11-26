"""Migration 0049 (I-63): EXECUTE lock-down of public.app_* on a Supabase-like Postgres.

The database is built to 0048 by a non-superuser migration login (real_pg
supabase_like=True), then production's exposure is reproduced (EXECUTE on every
app_* function for PUBLIC, anon, authenticated and service_role, plus Supabase's
default table grants) before 0049 and 0050 are applied as that login. Calls are
made the way PostgREST makes them: SET ROLE anon/authenticated, optionally with
request.jwt.claims carrying a real user's id."""

# ruff: noqa: E402, E501
from __future__ import annotations

import json
import uuid

import pytest

pytest.importorskip("pgserver")
psycopg = pytest.importorskip("psycopg")

from tests.support.real_pg import MIGRATOR, apply_range, as_user, throwaway_database
from tests.support.real_seed import seed_world

pytestmark = pytest.mark.filterwarnings("ignore")

CLIENT_ROLES = ("anon", "authenticated", "service_role")
RUNTIME_GRANTS = {
    "app_current_workspace_id()": ["app_api", "app_connection", "app_erasure", "app_foundation_reader", "app_integrity_guard",
                                   "app_outbox_relay", "app_rate_controller", "app_scheduler", "app_worker_general",
                                   "app_worker_send", "app_worker_sync"],
    "app_current_user_id()": ["app_api", "app_connection", "app_erasure", "app_foundation_reader", "app_integrity_guard"],
    "app_has_permission(text)": ["app_api", "app_connection", "app_erasure"],
    "app_current_workspace_role()": ["app_api", "app_connection", "app_erasure"],
    "app_create_in_app_notification(uuid,uuid,text,uuid,text,text)": ["app_api", "app_worker_general"],
    "app_admin_restrict_workspace(uuid,text,uuid)": ["app_api"],
    "app_erase_lead(uuid,uuid)": ["app_api"],
}


def app_functions(conn) -> list[tuple[str, str, bool]]:
    return conn.execute(
        "SELECT p.oid::regprocedure::text, p.proname, p.prorettype = 'trigger'::regtype "
        "FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
        "WHERE n.nspname = 'public' AND p.proname LIKE 'app\\_%' ORDER BY 1"
    ).fetchall()


@pytest.fixture(scope="module")
def uri():
    with throwaway_database(up_to=48, supabase_like=True) as value:
        su = psycopg.connect(value, autocommit=True)
        su.execute("GRANT USAGE ON SCHEMA public TO anon, authenticated, service_role")
        su.execute("GRANT ALL ON ALL TABLES IN SCHEMA public TO anon, authenticated, service_role")
        for sig, _, _ in app_functions(su):
            su.execute(f"GRANT EXECUTE ON FUNCTION public.{sig} TO PUBLIC, anon, authenticated, service_role")
        exposed = su.execute(
            "SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
            "WHERE n.nspname = 'public' AND p.proname LIKE 'app\\_%' "
            "AND has_function_privilege('anon', p.oid, 'EXECUTE')"
        ).fetchone()[0]
        assert exposed == 65  # what production shows today
        su.close()
        apply_range(as_user(value, MIGRATOR), 49, 50)
        yield value


@pytest.fixture()
def su(uri):
    conn = psycopg.connect(uri, autocommit=True)
    yield conn
    conn.close()


def test_no_client_role_can_execute_any_app_function(su):
    functions = app_functions(su)
    assert len(functions) == 65
    for sig, _, _ in functions:
        for role in CLIENT_ROLES:
            assert su.execute("SELECT has_function_privilege(%s, %s::regprocedure, 'EXECUTE')",
                              [role, f"public.{sig}"]).fetchone()[0] is False, (role, sig)
        acl = su.execute(
            "SELECT array_agg(a.grantee) FROM pg_proc p, aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) a "
            "WHERE p.oid = %s::regprocedure", [f"public.{sig}"]).fetchone()[0]
        assert 0 not in acl, f"PUBLIC still has EXECUTE on {sig}"


def test_runtime_roles_keep_what_they_need(su):
    for sig, roles in RUNTIME_GRANTS.items():
        for role in roles:
            assert su.execute("SELECT has_function_privilege(%s, %s::regprocedure, 'EXECUTE')",
                              [role, f"public.{sig}"]).fetchone()[0] is True, (role, sig)


def _args(name: str, argtypes: list[str], w) -> list:
    out = []
    for t in argtypes:
        out.append({"uuid": w.ws, "text": "probe", "bigint": 1, "jsonb": "{}",
                    "timestamp with time zone": "2099-01-01T00:00:00Z"}.get(t, [] if t.endswith("[]") else None))
    return out


@pytest.mark.parametrize("role,claims", [("anon", False), ("authenticated", False), ("authenticated", True), ("anon", True)])
def test_every_direct_rpc_call_is_refused(su, uri, role, claims):
    w = seed_world(su, running=False, campaign_type="STANDARD", members=1, enroll_first=False, config={})
    targets = su.execute(
        "SELECT p.proname, ARRAY(SELECT format_type(t, NULL) FROM unnest(p.proargtypes) t) "
        "FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
        "WHERE n.nspname = 'public' AND p.proname LIKE 'app\\_%' AND p.prorettype <> 'trigger'::regtype"
    ).fetchall()
    assert len(targets) == 30
    app = psycopg.connect(uri)
    try:
        for name, argtypes in targets:
            args = _args(name, argtypes, w)
            with pytest.raises(psycopg.errors.InsufficientPrivilege) as exc:
                with app.transaction():
                    app.execute(f"SET LOCAL ROLE {role}")
                    if claims:
                        app.execute("SELECT set_config('request.jwt.claims', %s, true)",
                                    [json.dumps({"sub": str(w.owner), "role": role})])
                    app.execute(f"SELECT * FROM public.{name}({', '.join(['%s'] * len(args))})", args)
            assert "permission denied for function" in str(exc.value), (name, str(exc.value))
    finally:
        app.close()


def test_the_proven_exploits_are_closed(su, uri):
    w = seed_world(su, running=False, campaign_type="STANDARD", members=1, enroll_first=False, config={})
    app = psycopg.connect(uri)
    try:
        for sql, args in (
            ("SELECT public.app_admin_restrict_workspace(%s, 'locked by anon', NULL)", [w.ws]),
            ("SELECT public.app_admin_restore_workspace(%s, NULL)", [w.ws]),
            ("SELECT public.app_create_in_app_notification(%s, %s, 'x', %s, 'Verify your account', 'https://evil.example')",
             [w.ws, w.owner, uuid.uuid4()]),
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                with app.transaction():
                    app.execute("SET LOCAL ROLE anon")
                    app.execute(sql, args)
    finally:
        app.close()
    assert su.execute("SELECT status FROM public.workspaces WHERE id=%s", [w.ws]).fetchone()[0] == "ACTIVE"


def test_new_functions_are_not_executable_by_default(uri, su):
    with psycopg.connect(as_user(uri, MIGRATOR), autocommit=True) as mig:
        mig.execute("CREATE FUNCTION public.app_future_probe() RETURNS int LANGUAGE sql AS 'SELECT 1'")
    try:
        for role in (*CLIENT_ROLES, "app_api"):
            assert su.execute("SELECT has_function_privilege(%s, 'public.app_future_probe()', 'EXECUTE')",
                              [role]).fetchone()[0] is False, role
    finally:
        su.execute("DROP FUNCTION public.app_future_probe()")


def test_0049_can_be_reapplied(uri, su):
    acl = lambda: su.execute(  # noqa: E731
        "SELECT string_agg(p.oid::regprocedure::text || '=' || coalesce(p.proacl::text, ''), ';' ORDER BY 1) "
        "FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
        "WHERE n.nspname = 'public' AND p.proname LIKE 'app\\_%'").fetchone()[0]
    before = acl()
    apply_range(as_user(uri, MIGRATOR), 49, 49)
    assert acl() == before
