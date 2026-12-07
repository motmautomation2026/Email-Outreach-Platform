"""A disposable real PostgreSQL for exercising migrations, RLS, grants and worker
SQL for real -- no Docker, never the production-linked Supabase project.

Uses `pgserver` (bundled Postgres binaries). Optional: tests that need it call
`pytest.importorskip("pgserver")`, so CI without it simply skips them.

Quirks handled here (the migrations themselves are never edited):
- Supabase provides `auth.users` and the `authenticated/anon/service_role` roles;
  they are stubbed.
- Some pre-0026 migrations verify their own grants with `has_table_privilege(...,
  'INSERT')`, which this build reports false for column-level grants, so their
  post-check blocks are stripped from the SQL text in memory. 0026+ checks are
  kept and therefore exercised.
"""

from __future__ import annotations

import os
import pathlib
import re
import shutil
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from urllib.parse import urlsplit, urlunsplit

MIGRATIONS = pathlib.Path(__file__).resolve().parents[3] / "supabase" / "migrations"
_POST_CHECK = re.compile(
    r"DO \$(?:postcondition|postflight)\$.*?\$(?:postcondition|postflight)\$;",
    re.S,
)
_FIRST_KEPT_CHECK = 26


def _migration_sql(path: pathlib.Path) -> str:
    sql = path.read_text(encoding="utf-8")
    if int(path.name[:4]) < _FIRST_KEPT_CHECK:
        sql = _POST_CHECK.sub("", sql)
    return sql


def database_uri(admin_uri: str, database: str) -> str:
    """`admin_uri` pointed at another database, keeping everything else.

    On Windows pgserver listens on TCP (`postgresql://postgres:@127.0.0.1:PORT/postgres`);
    on Linux it uses a unix socket and the directory is in the query
    (`postgresql://postgres:@/postgres?host=/tmp/...`). Only the path may change:
    cutting the string at its last "/" breaks the socket form.
    """
    return urlunsplit(urlsplit(admin_uri)._replace(path=f"/{database}"))


MIGRATOR = "sb_postgres"
# Production drift (found 2026-10-08): the ALTER FUNCTION ... OWNER TO <app role>
# statements of the early migrations never took effect there, so those functions
# are owned by `postgres`; 0039 was the first ownership repair. supabase_like
# reproduces that recorded state (an emulation, not proof of how it happened).
_FIRST_OWNERSHIP_REPAIR = 39
_EMULATE_OWNER_DRIFT = f"""
DO $drift$
DECLARE f regprocedure;
BEGIN
    FOR f IN
        SELECT p.oid::regprocedure FROM pg_catalog.pg_proc p
        JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname = 'public'
          AND pg_catalog.pg_get_userbyid(p.proowner)
              IN ('app_foundation_reader', 'app_erasure')
    LOOP
        EXECUTE pg_catalog.format('ALTER FUNCTION %s OWNER TO {MIGRATOR}', f);
    END LOOP;
END;
$drift$;
"""

# Production guard owners (read-only catalog check, 2026-12-07): the two campaign
# guards are owned by `postgres` (= MIGRATOR here); 0041 gave the two frozen-step
# guards to app_integrity_guard; app_guard_message_snapshot was always the
# migration user's. 0033/0034 assert the old owner in their postconditions, so the
# drift is applied once 0051 is in, right before the migrations prepared after it.
_GUARD_OWNER_SNAPSHOT_AFTER = 51
_EMULATE_GUARD_OWNERS = f"""
ALTER FUNCTION public.app_guard_campaign_snapshot() OWNER TO {MIGRATOR};
ALTER FUNCTION public.app_guard_campaign_config() OWNER TO {MIGRATOR};
"""
PROD_GUARD_OWNERS = {
    "app_guard_campaign_snapshot": MIGRATOR,
    "app_guard_campaign_config": MIGRATOR,
    "app_guard_frozen_sequence_steps": "app_integrity_guard",
    "app_guard_frozen_step_attachments": "app_integrity_guard",
    "app_guard_message_snapshot": MIGRATOR,
}


def _check_guard_owners(conn: Any) -> None:
    rows = conn.execute(
        "SELECT p.proname, pg_catalog.pg_get_userbyid(p.proowner)"
        " FROM pg_catalog.pg_proc p"
        " JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace"
        " WHERE n.nspname = 'public' AND p.proname = ANY(%s)",
        [list(PROD_GUARD_OWNERS)],
    ).fetchall()
    if dict(rows) != PROD_GUARD_OWNERS:
        raise RuntimeError(f"guard owners differ from production: {dict(rows)}")


def as_user(uri: str, user: str) -> str:
    """`uri` with a different user name (pgserver trusts local connections)."""
    parts = urlsplit(uri)
    host = parts.netloc.rsplit("@", 1)[-1]
    return urlunsplit(parts._replace(netloc=f"{user}@{host}"))


@contextmanager
def throwaway_database(
    up_to: int | None = None, *, supabase_like: bool = False
) -> Iterator[str]:
    """Yield a superuser connection URI to a fresh database with the migrations
    (through `up_to`, default all) applied. The server is stopped and its data
    directory deleted on exit.

    supabase_like=True mimics Supabase's `postgres` role instead of applying the
    migrations as a superuser: they run as MIGRATOR, a NOSUPERUSER CREATEROLE
    BYPASSRLS login that owns the database and the public schema (so it owns
    every table it creates), while `auth.users` (with `email`) belongs to the
    real superuser, as in Supabase. Connect as MIGRATOR with
    `as_user(uri, MIGRATOR)` to act as the backend's login role. Grants and
    ownership changes that only a superuser could make then fail here as they
    would on Supabase.
    """
    import pgserver
    import psycopg

    # OUTLY_REAL_PG_SUPABASE_LIKE=1 runs every real-PG test file on the mimic.
    if os.environ.get("OUTLY_REAL_PG_SUPABASE_LIKE") == "1":
        supabase_like = True
    data_dir = pathlib.Path(tempfile.mkdtemp(prefix="outly_pg_"))
    server = pgserver.get_server(data_dir, cleanup_mode="stop")
    try:
        admin_uri = server.get_uri()
        with psycopg.connect(admin_uri, autocommit=True) as admin:
            if supabase_like:
                admin.execute(
                    f"CREATE ROLE {MIGRATOR} LOGIN NOSUPERUSER CREATEROLE CREATEDB "
                    "BYPASSRLS"
                )
                admin.execute(f"CREATE DATABASE outly OWNER {MIGRATOR}")
            else:
                admin.execute("CREATE DATABASE outly")
        uri = database_uri(admin_uri, "outly")
        with psycopg.connect(uri, autocommit=True) as conn:
            conn.execute("CREATE SCHEMA IF NOT EXISTS auth")
            conn.execute("CREATE TABLE IF NOT EXISTS auth.users (id uuid PRIMARY KEY)")
            for role in ("authenticated", "anon", "service_role"):
                conn.execute(f"CREATE ROLE {role} NOLOGIN")
            if supabase_like:
                conn.execute("ALTER TABLE auth.users ADD COLUMN email text")
                conn.execute(f"ALTER SCHEMA public OWNER TO {MIGRATOR}")
                conn.execute(f"GRANT USAGE ON SCHEMA auth TO {MIGRATOR}")
                conn.execute(
                    f"GRANT SELECT, REFERENCES ON auth.users TO {MIGRATOR} "
                    "WITH GRANT OPTION"
                )
        migrate_uri = as_user(uri, MIGRATOR) if supabase_like else uri
        with (
            psycopg.connect(migrate_uri, autocommit=True) as conn,
            psycopg.connect(uri, autocommit=True) as superuser,
        ):
            for path in sorted(MIGRATIONS.glob("*.sql")):
                number = int(path.name[:4])
                if up_to is not None and number > up_to:
                    break
                try:
                    conn.execute(_migration_sql(path))
                except Exception as exc:
                    raise RuntimeError(f"{path.name}: {exc}") from exc
                if supabase_like and number < _FIRST_OWNERSHIP_REPAIR:
                    superuser.execute(_EMULATE_OWNER_DRIFT)
                if supabase_like and number == _GUARD_OWNER_SNAPSHOT_AFTER:
                    superuser.execute(_EMULATE_GUARD_OWNERS)
                    _check_guard_owners(superuser)
            owners_emulated = up_to is None or up_to >= _GUARD_OWNER_SNAPSHOT_AFTER
            if supabase_like and owners_emulated:
                _check_guard_owners(superuser)
            if supabase_like:
                # Production's login role can SET ROLE to the runtime roles (every
                # API request does SET LOCAL ROLE app_api); no migration grants
                # that, so give the mimic the same membership.
                superuser.execute(
                    f"GRANT app_api, app_connection, app_worker_general, "
                    f"app_worker_send, app_worker_sync, app_scheduler TO {MIGRATOR} "
                    "WITH SET TRUE"
                )
        yield uri
    finally:
        server.cleanup()
        shutil.rmtree(data_dir, ignore_errors=True)


def apply_range(uri: str, first: int, last: int) -> None:
    """Apply migrations first..last (inclusive) to an existing database."""
    import psycopg

    with psycopg.connect(uri, autocommit=True) as conn:
        for path in sorted(MIGRATIONS.glob("*.sql")):
            number = int(path.name[:4])
            if first <= number <= last:
                conn.execute(_migration_sql(path))


def connect(uri: str, **kwargs: Any) -> Any:
    import psycopg

    return psycopg.connect(uri, **kwargs)
