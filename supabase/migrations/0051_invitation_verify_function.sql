-- Let the public invitation screen look up its invitation (I-64).
-- Forward migration per CLAUDE.md/AGENTS.md. Apply AFTER 0049 (EXECUTE lock-down; the
-- preflight refuses otherwise) and after 0050. No dependency on 0050's bodies.
--
-- Migration review
--   Purpose:        GET /api/v1/invitations/verify is public (the invitee may be signed
--                   out), so it runs as app_api with no app.user_id / app.workspace_id.
--                   It looked the invitation up with a plain SELECT on
--                   workspace_invitations by token_digest. app_api has no SELECT grant on
--                   token_digest (0002 column grant, on purpose) and its RLS policy needs
--                   a workspace context, so production answers every verify with
--                   "permission denied for table workspace_invitations" (HTTP 500).
--                   This adds one narrow SECURITY DEFINER lookup for that route, owned by
--                   the isolated read-only helper role (the 0001 cross-tenant discovery
--                   pattern). app_api's own grants and policies stay exactly as they are.
--   Creates:        - public.app_verify_workspace_invitation(p_token_digest text)
--                     RETURNS TABLE (workspace_name, invited_email, role_code, status,
--                     expires_at). LANGUAGE sql, STABLE, SECURITY DEFINER,
--                     search_path = ''. At most one row (token_digest is UNIQUE); never
--                     the digest, ids, inviter or any other column. Status and expiry are
--                     returned so the API keeps its 404/410 answers.
--                   - policy workspace_invitations_foundation_reader_select
--                     (FOR SELECT TO app_foundation_reader USING (true)), like the 0001
--                     foundation-reader policies on workspaces/profiles/memberships.
--   Modifies:       app_foundation_reader gets column SELECT on workspace_invitations
--                   (workspace_id, invited_email, role_code, status, expires_at,
--                   token_digest). It already reads workspaces (id, name, status).
--   Deletes:        nothing.
--   Constraints / indexes:  none; the lookup uses workspace_invitations_token_digest_key.
--   RLS/security:   EXECUTE revoked from PUBLIC, anon, authenticated and service_role and
--                   granted to app_api only (the role the verify route runs as). A caller
--                   must already hold the raw token's SHA-256 digest; the token is 256
--                   random bits and only its digest is stored. app_foundation_reader is
--                   NOLOGIN, NOBYPASSRLS, has no members (app_api is checked) and no
--                   write grant here, so its new read is reachable only through the
--                   functions it owns. 0049's invariants (no app_* function executable by
--                   PUBLIC or a Supabase client role) are re-checked; 0049's default
--                   privileges are not touched.
--   Owner:          app_foundation_reader, the isolated owner scripts/check_migrations.py
--                   requires for definer functions. Not `postgres` (which owns the other
--                   app_* functions in production only through the drift 0039/0041
--                   repaired): `postgres` is BYPASSRLS and owns every table, so the body
--                   would run with full rights. The migration user borrows the role (WITH
--                   INHERIT, SET) and CREATE on schema public only if it lacks them, the
--                   0041 pattern already applied in production, and gives both back
--                   before COMMIT. The postcondition proves the owner can read the
--                   columns and has a SELECT policy on both FORCE-RLS tables, otherwise
--                   every invitation would silently look "not found".
--   Functions/triggers:  the one function above; no triggers.
--   Existing data:  none touched.
--   Application:    the backend calls this function from verify (same change set). Old
--                   code keeps failing exactly as today; new code without this migration
--                   fails the same way (function missing). Apply the migration first,
--                   then deploy. Readiness (app.core.preflight) reports 0051 as FAIL
--                   until it is applied.
--   Risk:           low. Additive; one atomic transaction; re-runnable.
--   Rollback:       DROP FUNCTION public.app_verify_workspace_invitation(text);
--                   DROP POLICY workspace_invitations_foundation_reader_select ON
--                   public.workspace_invitations;
--                   REVOKE SELECT ON public.workspace_invitations FROM app_foundation_reader;
--                   (verify then returns 500 again, as before this migration).

BEGIN;
SET LOCAL search_path = '';

DO $preflight$
BEGIN
    IF pg_catalog.to_regclass('public.workspace_invitations') IS NULL
       OR pg_catalog.to_regclass('public.workspaces') IS NULL THEN
        RAISE EXCEPTION '0051 requires 0001/0002 to already be applied';
    END IF;
    IF (SELECT pg_catalog.count(*) FROM pg_catalog.pg_roles
        WHERE rolname IN ('app_api', 'app_foundation_reader')) <> 2 THEN
        RAISE EXCEPTION '0051 requires the app_api and app_foundation_reader roles (0001)';
    END IF;
    IF pg_catalog.to_regprocedure('public.app_admin_restrict_workspace(uuid, text, uuid)') IS NULL
       OR pg_catalog.has_function_privilege('anon', 'public.app_admin_restrict_workspace(uuid, text, uuid)', 'EXECUTE') THEN
        RAISE EXCEPTION '0051 requires 0049_lock_down_app_function_execute.sql to be applied first';
    END IF;
END;
$preflight$;

-- Borrow the owner role, and CREATE on schema public for it (needed to own a function
-- there), only when missing; both are given back below.
DO $elevate$
BEGIN
    IF NOT pg_catalog.pg_has_role(CURRENT_USER, 'app_foundation_reader', 'USAGE') THEN
        GRANT app_foundation_reader TO CURRENT_USER WITH INHERIT TRUE, SET TRUE;
        PERFORM pg_catalog.set_config('m0051.elevated', 'on', true);
    END IF;
    IF NOT pg_catalog.has_schema_privilege('app_foundation_reader', 'public', 'CREATE') THEN
        GRANT CREATE ON SCHEMA public TO app_foundation_reader;
        PERFORM pg_catalog.set_config('m0051.schema_create', 'on', true);
    END IF;
END;
$elevate$;

GRANT SELECT (workspace_id, invited_email, role_code, status, expires_at, token_digest)
    ON public.workspace_invitations TO app_foundation_reader;
DROP POLICY IF EXISTS workspace_invitations_foundation_reader_select ON public.workspace_invitations;
CREATE POLICY workspace_invitations_foundation_reader_select ON public.workspace_invitations
    FOR SELECT TO app_foundation_reader USING (true);

CREATE OR REPLACE FUNCTION public.app_verify_workspace_invitation(p_token_digest text)
RETURNS TABLE (
    workspace_name text,
    invited_email text,
    role_code text,
    status text,
    expires_at timestamptz
)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = ''
AS $function$
    SELECT w.name, i.invited_email, i.role_code, i.status, i.expires_at
    FROM public.workspace_invitations AS i
    JOIN public.workspaces AS w ON w.id = i.workspace_id
    WHERE i.token_digest = p_token_digest
$function$;

ALTER FUNCTION public.app_verify_workspace_invitation(text) OWNER TO app_foundation_reader;

COMMENT ON FUNCTION public.app_verify_workspace_invitation(text) IS
    'Public accept-invite screen (GET /invitations/verify): display fields of the invitation '
    'with this token digest. Read-only; app_api only (0051).';

REVOKE ALL ON FUNCTION public.app_verify_workspace_invitation(text)
    FROM PUBLIC, anon, authenticated, service_role;
GRANT EXECUTE ON FUNCTION public.app_verify_workspace_invitation(text) TO app_api;

-- It runs with its owner's rights: an unknown digest is simply no row (a missing grant
-- would raise). Done while the owner role is still borrowed: afterwards the migration
-- user has no EXECUTE on it, by design.
DO $probe$
BEGIN
    IF EXISTS (SELECT 1 FROM public.app_verify_workspace_invitation(pg_catalog.repeat('0', 64))) THEN
        RAISE EXCEPTION '0051 postcondition failed: returned a row for an unknown digest';
    END IF;
END;
$probe$;

DO $revoke_elevation$
BEGIN
    IF pg_catalog.current_setting('m0051.schema_create', true) = 'on' THEN
        REVOKE CREATE ON SCHEMA public FROM app_foundation_reader;
    END IF;
    IF pg_catalog.current_setting('m0051.elevated', true) = 'on' THEN
        REVOKE app_foundation_reader FROM CURRENT_USER;
    END IF;
END;
$revoke_elevation$;

DO $postcondition$
DECLARE
    fn constant pg_catalog.regprocedure := 'public.app_verify_workspace_invitation(text)'::pg_catalog.regprocedure;
    f record;
    bad text;
    col text;
BEGIN
    SELECT p.prosecdef, p.proconfig, p.provolatile, pg_catalog.pg_get_userbyid(p.proowner) AS owner
    INTO f
    FROM pg_catalog.pg_proc AS p
    WHERE p.oid = fn;

    IF f.owner <> 'app_foundation_reader' THEN
        RAISE EXCEPTION '0051 postcondition failed: % is owned by %', fn, f.owner;
    END IF;
    IF NOT f.prosecdef THEN
        RAISE EXCEPTION '0051 postcondition failed: % is not SECURITY DEFINER', fn;
    END IF;
    IF f.proconfig IS DISTINCT FROM ARRAY['search_path=""']::text[] THEN
        RAISE EXCEPTION '0051 postcondition failed: % search_path is %', fn, f.proconfig;
    END IF;
    IF f.provolatile <> 's' THEN
        RAISE EXCEPTION '0051 postcondition failed: % is not STABLE', fn;
    END IF;

    -- The owner can read what the body reads, through FORCE row-level security.
    FOREACH col IN ARRAY ARRAY['workspace_id', 'invited_email', 'role_code', 'status', 'expires_at', 'token_digest'] LOOP
        IF NOT pg_catalog.has_column_privilege('app_foundation_reader', 'public.workspace_invitations', col, 'SELECT') THEN
            RAISE EXCEPTION '0051 postcondition failed: app_foundation_reader cannot read workspace_invitations.%', col;
        END IF;
    END LOOP;
    IF NOT pg_catalog.has_column_privilege('app_foundation_reader', 'public.workspaces', 'name', 'SELECT')
       OR NOT pg_catalog.has_column_privilege('app_foundation_reader', 'public.workspaces', 'id', 'SELECT') THEN
        RAISE EXCEPTION '0051 postcondition failed: app_foundation_reader cannot read workspaces (id, name)';
    END IF;
    SELECT pg_catalog.string_agg(t, ', ') INTO bad
    FROM (VALUES ('workspace_invitations'), ('workspaces')) AS x(t)
    WHERE NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_policies AS pol
        WHERE pol.schemaname = 'public' AND pol.tablename = x.t
          AND pol.cmd IN ('SELECT', 'ALL') AND pol.permissive = 'PERMISSIVE'
          AND 'app_foundation_reader' = ANY (pol.roles) AND pol.qual = 'true');
    IF bad IS NOT NULL THEN
        RAISE EXCEPTION '0051 postcondition failed: no app_foundation_reader SELECT policy on %', bad;
    END IF;

    -- The owner stays isolated.
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'app_foundation_reader'
               AND (rolcanlogin OR rolbypassrls OR rolsuper)) THEN
        RAISE EXCEPTION '0051 postcondition failed: app_foundation_reader can log in or bypass RLS';
    END IF;
    IF pg_catalog.pg_has_role('app_api', 'app_foundation_reader', 'MEMBER') THEN
        RAISE EXCEPTION '0051 postcondition failed: app_api is a member of app_foundation_reader';
    END IF;
    IF pg_catalog.current_setting('m0051.schema_create', true) = 'on'
       AND pg_catalog.has_schema_privilege('app_foundation_reader', 'public', 'CREATE') THEN
        RAISE EXCEPTION '0051 postcondition failed: app_foundation_reader kept CREATE on schema public';
    END IF;
    IF pg_catalog.current_setting('m0051.elevated', true) = 'on'
       AND pg_catalog.pg_has_role(CURRENT_USER, 'app_foundation_reader', 'USAGE') THEN
        RAISE EXCEPTION '0051 postcondition failed: still acting as app_foundation_reader';
    END IF;

    -- Exactly one grantee besides the owner: app_api.
    IF NOT pg_catalog.has_function_privilege('app_api', fn, 'EXECUTE') THEN
        RAISE EXCEPTION '0051 postcondition failed: app_api cannot execute %', fn;
    END IF;
    SELECT pg_catalog.string_agg(DISTINCT CASE WHEN a.grantee = 0 THEN 'PUBLIC'
                                          ELSE pg_catalog.pg_get_userbyid(a.grantee) END, ', ')
    INTO bad
    FROM pg_catalog.pg_proc AS p,
         pg_catalog.aclexplode(COALESCE(p.proacl, pg_catalog.acldefault('f', p.proowner))) AS a
    WHERE p.oid = fn AND a.grantee <> p.proowner
      AND a.grantee <> (SELECT oid FROM pg_catalog.pg_roles WHERE rolname = 'app_api');
    IF bad IS NOT NULL THEN
        RAISE EXCEPTION '0051 postcondition failed: % is also executable by %', fn, bad;
    END IF;

    -- 0049's invariants still hold for every app_* function.
    SELECT pg_catalog.string_agg(p.oid::pg_catalog.regprocedure::text || ' -> ' || c.r, '; ') INTO bad
    FROM pg_catalog.pg_proc AS p
    JOIN pg_catalog.pg_namespace AS n ON n.oid = p.pronamespace
    CROSS JOIN (VALUES ('anon'), ('authenticated'), ('service_role')) AS c(r)
    WHERE n.nspname = 'public' AND p.proname LIKE 'app\_%'
      AND pg_catalog.has_function_privilege(c.r, p.oid, 'EXECUTE');
    IF bad IS NOT NULL THEN
        RAISE EXCEPTION '0051 postcondition failed: executable by a client role: %', bad;
    END IF;
    SELECT pg_catalog.string_agg(p.oid::pg_catalog.regprocedure::text, ', ') INTO bad
    FROM pg_catalog.pg_proc AS p
    JOIN pg_catalog.pg_namespace AS n ON n.oid = p.pronamespace
    WHERE n.nspname = 'public' AND p.proname LIKE 'app\_%'
      AND EXISTS (
          SELECT 1 FROM pg_catalog.aclexplode(
              COALESCE(p.proacl, pg_catalog.acldefault('f', p.proowner))) AS a
          WHERE a.grantee = 0);
    IF bad IS NOT NULL THEN
        RAISE EXCEPTION '0051 postcondition failed: executable by PUBLIC: %', bad;
    END IF;
END;
$postcondition$;

COMMIT;
