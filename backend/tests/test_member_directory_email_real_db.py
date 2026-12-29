"""Migration 0061 (SCRUM-184): the Team page's member emails, as app_api on a
Supabase-like PostgreSQL built to 0060, before and after the migration."""

# ruff: noqa: E402
from __future__ import annotations

import pytest

pytest.importorskip("pgserver")
psycopg = pytest.importorskip("psycopg")

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.api.deps import WorkspaceContext, get_db, get_workspace_context
from app.db.context import set_transaction_context
from app.main import app
from tests.support.real_pg import MIGRATOR, apply_range, as_user, throwaway_database
from tests.support.real_seed import seed_world

pytestmark = pytest.mark.filterwarnings("ignore")


def test_members_carry_their_email_only_within_the_workspace() -> None:
    with throwaway_database(up_to=60, supabase_like=True) as uri:
        with psycopg.connect(uri, autocommit=True) as su:
            ours, theirs = seed_world(su), seed_world(su)
            for world, domain in ((ours, "ours.test"), (theirs, "theirs.test")):
                for name in ("owner", "manager", "member"):
                    su.execute(
                        "UPDATE auth.users SET email = %s WHERE id = %s",
                        [f"{name}@{domain}", getattr(world, name)],
                    )
        login = as_user(uri, MIGRATOR)
        engine = create_engine("postgresql+psycopg://" + login.split("://", 1)[1])

        def members(user, ws) -> list[dict]:
            session = sessionmaker(bind=engine)()
            session.execute(text("SET LOCAL ROLE app_api"))
            set_transaction_context(session, user_id=user, workspace_id=ws)
            context = WorkspaceContext(
                workspace_id=ws, user_id=user, role_code="VIEWER"
            )
            app.dependency_overrides[get_db] = lambda: session
            app.dependency_overrides[get_workspace_context] = lambda: context
            try:
                response = TestClient(app).get(f"/api/v1/workspaces/{ws}/members")
                assert response.status_code == 200, response.text
                return response.json()
            finally:
                app.dependency_overrides.clear()
                session.close()

        before = members(ours.member, ours.ws)
        assert [m["email"] for m in before] == [None] * 3  # the new code, old database
        engine.dispose()

        apply_range(login, 61, 61)

        after = members(ours.member, ours.ws)
        assert {m["email"] for m in after} == {
            "owner@ours.test",
            "manager@ours.test",
            "member@ours.test",
        }
        # Nothing else about the listing changed.
        assert [{**m, "email": None} for m in after] == before
        # Knowing another workspace's id is not enough.
        assert members(ours.member, theirs.ws) == []
        engine.dispose()

        with psycopg.connect(uri, autocommit=True) as su:
            # The same grants as in production before 0061, and no others.
            grants = su.execute(
                "SELECT a.grantee::regrole::text, a.privilege_type, a.is_grantable "
                "FROM pg_proc p, aclexplode(p.proacl) a WHERE p.oid = "
                "'public.app_list_workspace_members()'::regprocedure"
            ).fetchall()
            assert set(grants) == {
                (role, "EXECUTE", False)
                for role in (MIGRATOR, "app_api", "app_foundation_reader")
            }
            for role in ("anon", "authenticated", "service_role", "app_worker_general"):
                assert su.execute(
                    "SELECT has_function_privilege(%s, "
                    "'public.app_list_workspace_members()', 'EXECUTE')",
                    [role],
                ).fetchone() == (False,), role
            assert su.execute(
                "SELECT has_table_privilege('app_api', 'auth.users', 'SELECT')"
            ).fetchone() == (False,)
