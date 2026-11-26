-- Lock down EXECUTE on every public.app_* function (I-63, severity S1).
-- Forward migration per CLAUDE.md/AGENTS.md. Apply BEFORE 0050 (invitation function fix).
--
-- Migration review
--   Purpose:        In production every public.app_* function is executable by PUBLIC,
--                   anon, authenticated and service_role. The anon key ships in the
--                   frontend bundle, so PostgREST (/rest/v1/rpc/<fn>) lets anyone call
--                   them. Proven exploitable on a Supabase-like database (see the
--                   I-63 report): app_admin_restrict_workspace / app_admin_restore_workspace
--                   (any workspace, no operator check) and app_create_in_app_notification
--                   (any member of any workspace, arbitrary text and link). This removes
--                   every EXECUTE grant to PUBLIC and the three Supabase client roles and
--                   re-grants each function only to the app roles that need it.
--   Creates:        nothing (a temporary probe function is created and dropped inside
--                   the postcondition).
--   Modifies:       privileges only:
--                   - REVOKE ALL on all 65 public.app_* functions FROM PUBLIC, anon,
--                     authenticated, service_role;
--                   - GRANT EXECUTE per the list below (derived from the catalog: the
--                     migrations' own grants, RLS policies, column defaults/constraints
--                     and nested calls; trigger functions need no EXECUTE grant);
--                   - default privileges of the migration role: new functions are no
--                     longer executable by PUBLIC (global) or by anon / authenticated /
--                     service_role (schema public).
--   Deletes:        nothing.
--   Constraints / indexes / RLS policies:  none changed.
--   Functions/triggers:  no definitions change; owners unchanged.
--   Existing data:  none touched.
--   Owners:         a REVOKE/GRANT on a function is made as its owner. Where the
--                   migration role cannot already act as an owner (app_erasure,
--                   app_integrity_guard, app_foundation_reader), it is given that role WITH
--                   INHERIT, SET for this transaction only (the 0018/0039/0041 pattern) and
--                   gives it back before COMMIT.
--   Application:    none required: the backend and workers connect as their own roles,
--                   which keep every function they use. Outly does not use the Data API
--                   (PostgREST); only Auth and Storage, which do not call these.
--   Risk:           medium-low. Privileges only, one atomic transaction. If a grant in
--                   production was made by a role this migration cannot act as (e.g.
--                   supabase_admin), the postcondition aborts the whole migration instead
--                   of leaving a partial lock-down.
--   Rollback:       GRANT EXECUTE ON FUNCTION <each> TO PUBLIC (re-opens the hole; only
--                   to recover a broken app path) and
--                   ALTER DEFAULT PRIVILEGES GRANT EXECUTE ON FUNCTIONS TO PUBLIC.

BEGIN;
SET LOCAL search_path = '';

-- Which app role needs which function. One list drives both the grants and the
-- postcondition.
CREATE TEMPORARY TABLE m0049_grants (fn text NOT NULL, grantee text NOT NULL) ON COMMIT DROP;
INSERT INTO m0049_grants (fn, grantee)
SELECT f, r
FROM (VALUES
    ('public.app_accept_workspace_invitation(text)', ARRAY['app_api']),
    ('public.app_admin_restore_workspace(uuid, uuid)', ARRAY['app_api']),
    ('public.app_admin_restrict_workspace(uuid, text, uuid)', ARRAY['app_api']),
    ('public.app_bootstrap_workspace(text, text)', ARRAY['app_api']),
    ('public.app_create_in_app_notification(uuid, uuid, text, uuid, text, text)', ARRAY['app_api', 'app_worker_general']),
    ('public.app_create_workspace_invitation(text, text, text, timestamptz)', ARRAY['app_api']),
    ('public.app_current_user_id()', ARRAY['app_api', 'app_connection', 'app_erasure', 'app_foundation_reader', 'app_integrity_guard']),
    ('public.app_current_workspace_id()', ARRAY['app_api', 'app_connection', 'app_erasure', 'app_foundation_reader', 'app_integrity_guard',
                                               'app_outbox_relay', 'app_rate_controller', 'app_scheduler', 'app_worker_general',
                                               'app_worker_send', 'app_worker_sync']),
    ('public.app_current_workspace_role()', ARRAY['app_api', 'app_connection', 'app_erasure']),
    ('public.app_delete_campaign(uuid, uuid)', ARRAY['app_api']),
    ('public.app_delete_mailbox(uuid, uuid)', ARRAY['app_api']),
    ('public.app_delete_workspace(uuid, text)', ARRAY['app_api']),
    ('public.app_erase_campaign(uuid, uuid)', ARRAY['app_api']),
    ('public.app_erase_lead(uuid, uuid)', ARRAY['app_api']),
    ('public.app_has_permission(text)', ARRAY['app_api', 'app_connection', 'app_erasure']),
    ('public.app_list_my_workspaces()', ARRAY['app_api']),
    ('public.app_list_workspace_members()', ARRAY['app_api']),
    ('public.app_purge_campaign(uuid, uuid)', ARRAY['app_api']),
    ('public.app_purge_import(uuid, uuid)', ARRAY['app_api']),
    ('public.app_purge_lead_list(uuid, uuid)', ARRAY['app_api']),
    ('public.app_purge_mailbox(uuid, uuid)', ARRAY['app_api']),
    ('public.app_purge_template(uuid, uuid)', ARRAY['app_api']),
    ('public.app_revoke_membership(uuid, bigint)', ARRAY['app_api']),
    ('public.app_revoke_workspace_invitation(uuid)', ARRAY['app_api']),
    ('public.app_transfer_workspace_ownership(uuid, bigint, bigint)', ARRAY['app_api']),
    ('public.app_update_membership_role(uuid, text, bigint)', ARRAY['app_api'])
) AS g(f, roles), LATERAL pg_catalog.unnest(g.roles) AS r;
-- Not listed on purpose: the 35 trigger functions (EXECUTE is not checked when a
-- trigger fires) and app_erasure_authorize / app_erasure_audit /
-- app_erase_recipient_records / app_delete_send_history (called only by commands
-- owned by their own owner, app_erasure).

DO $preflight$
DECLARE
    missing text;
BEGIN
    SELECT pg_catalog.string_agg(DISTINCT g.fn, ', ') INTO missing
    FROM m0049_grants AS g WHERE pg_catalog.to_regprocedure(g.fn) IS NULL;
    IF missing IS NOT NULL THEN
        RAISE EXCEPTION '0049 preflight: functions not found (apply earlier migrations first): %', missing;
    END IF;
    SELECT pg_catalog.string_agg(DISTINCT g.grantee, ', ') INTO missing
    FROM m0049_grants AS g
    WHERE NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles AS r WHERE r.rolname = g.grantee);
    IF missing IS NOT NULL THEN
        RAISE EXCEPTION '0049 preflight: roles not found: %', missing;
    END IF;
    IF EXISTS (
        SELECT 1 FROM (VALUES ('anon'), ('authenticated'), ('service_role')) AS c(r)
        WHERE NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles AS x WHERE x.rolname = c.r)
    ) THEN
        RAISE EXCEPTION '0049 preflight: Supabase roles anon/authenticated/service_role are required';
    END IF;
END;
$preflight$;

-- Act as each function owner the migration role cannot already act as.
DO $elevate$
DECLARE
    owner_name text;
    elevated text[] := ARRAY[]::text[];
BEGIN
    FOR owner_name IN
        SELECT DISTINCT pg_catalog.pg_get_userbyid(p.proowner)
        FROM pg_catalog.pg_proc AS p
        JOIN pg_catalog.pg_namespace AS n ON n.oid = p.pronamespace
        WHERE n.nspname = 'public' AND p.proname LIKE 'app\_%'
    LOOP
        IF NOT pg_catalog.pg_has_role(CURRENT_USER, owner_name, 'USAGE') THEN
            EXECUTE pg_catalog.format('GRANT %I TO CURRENT_USER WITH INHERIT TRUE, SET TRUE', owner_name);
            elevated := elevated || owner_name;
        END IF;
    END LOOP;
    PERFORM pg_catalog.set_config('m0049.elevated', pg_catalog.array_to_string(elevated, ','), true);
END;
$elevate$;

DO $revoke$
DECLARE
    f pg_catalog.regprocedure;
BEGIN
    FOR f IN
        SELECT p.oid::pg_catalog.regprocedure
        FROM pg_catalog.pg_proc AS p
        JOIN pg_catalog.pg_namespace AS n ON n.oid = p.pronamespace
        WHERE n.nspname = 'public' AND p.proname LIKE 'app\_%'
    LOOP
        EXECUTE pg_catalog.format(
            'REVOKE ALL ON FUNCTION %s FROM PUBLIC, anon, authenticated, service_role', f);
    END LOOP;
END;
$revoke$;

DO $grant$
DECLARE
    g record;
BEGIN
    FOR g IN SELECT fn, grantee FROM m0049_grants LOOP
        EXECUTE pg_catalog.format(
            'GRANT EXECUTE ON FUNCTION %s TO %I', pg_catalog.to_regprocedure(g.fn), g.grantee);
    END LOOP;
END;
$grant$;

-- Functions created later by this role are not executable by anyone until granted.
-- (The built-in PUBLIC default can only be removed globally, not per schema.)
ALTER DEFAULT PRIVILEGES REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;
ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE EXECUTE ON FUNCTIONS FROM anon, authenticated, service_role;

DO $revoke_elevation$
DECLARE
    owner_name text;
BEGIN
    FOREACH owner_name IN ARRAY pg_catalog.string_to_array(
        pg_catalog.current_setting('m0049.elevated', true), ',')
    LOOP
        EXECUTE pg_catalog.format('REVOKE %I FROM CURRENT_USER', owner_name);
    END LOOP;
END;
$revoke_elevation$;

DO $postcondition$
DECLARE
    bad text;
    owner_name text;
BEGIN
    -- 1. No Supabase client role and no PUBLIC grant on any app_* function.
    SELECT pg_catalog.string_agg(p.oid::pg_catalog.regprocedure::text || ' -> ' || c.r, '; ') INTO bad
    FROM pg_catalog.pg_proc AS p
    JOIN pg_catalog.pg_namespace AS n ON n.oid = p.pronamespace
    CROSS JOIN (VALUES ('anon'), ('authenticated'), ('service_role')) AS c(r)
    WHERE n.nspname = 'public' AND p.proname LIKE 'app\_%'
      AND pg_catalog.has_function_privilege(c.r, p.oid, 'EXECUTE');
    IF bad IS NOT NULL THEN
        RAISE EXCEPTION '0049 postcondition failed: still executable by a client role: %', bad;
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
        RAISE EXCEPTION '0049 postcondition failed: still executable by PUBLIC: %', bad;
    END IF;

    -- 2. Every app role keeps what it needs.
    SELECT pg_catalog.string_agg(g.fn || ' -> ' || g.grantee, '; ') INTO bad
    FROM m0049_grants AS g
    WHERE NOT pg_catalog.has_function_privilege(g.grantee, pg_catalog.to_regprocedure(g.fn), 'EXECUTE');
    IF bad IS NOT NULL THEN
        RAISE EXCEPTION '0049 postcondition failed: app role lost EXECUTE: %', bad;
    END IF;

    -- 3. A new function made by this role is not executable by PUBLIC or the client roles.
    CREATE FUNCTION public.m0049_default_privilege_probe() RETURNS integer
        LANGUAGE sql IMMUTABLE AS 'SELECT 1';
    IF pg_catalog.has_function_privilege('anon', 'public.m0049_default_privilege_probe()', 'EXECUTE')
       OR pg_catalog.has_function_privilege('authenticated', 'public.m0049_default_privilege_probe()', 'EXECUTE')
       OR pg_catalog.has_function_privilege('service_role', 'public.m0049_default_privilege_probe()', 'EXECUTE')
       OR pg_catalog.has_function_privilege('app_api', 'public.m0049_default_privilege_probe()', 'EXECUTE') THEN
        RAISE EXCEPTION '0049 postcondition failed: new functions are still executable by default';
    END IF;
    DROP FUNCTION public.m0049_default_privilege_probe();

    -- 4. The borrowed owner roles were given back.
    FOREACH owner_name IN ARRAY pg_catalog.string_to_array(
        pg_catalog.current_setting('m0049.elevated', true), ',')
    LOOP
        IF pg_catalog.pg_has_role(CURRENT_USER, owner_name, 'USAGE') THEN
            RAISE EXCEPTION '0049 postcondition failed: still acting as %', owner_name;
        END IF;
    END LOOP;
END;
$postcondition$;

COMMIT;
