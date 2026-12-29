-- Show each member's sign-in email on the Team page (SCRUM-184).
--
-- Migration:      0061_member_directory_email.sql
-- Purpose:        GET /workspaces/{id}/members reads app_list_workspace_members(), which
--                 never returned an email, so the Email column on the Team page is empty.
--                 The address lives in auth.users, which only the migration role can read.
-- Order:          Needs 0001. Independent of 0049-0060 and of the code: without it the
--                 column stays empty, as today. Restart (or deploy) the backend after
--                 applying it: a connection that already prepared the old query fails with
--                 "cached plan must not change result type" until it is reopened.
-- Creates:        Nothing new.
-- Modifies:       public.app_list_workspace_members(): dropped and created again with one
--                 more column at the end, email. Same rows, same conditions, same order.
-- Deletes:        Nothing.
-- Constraints/indexes: None. auth.users is read by primary key.
-- Functions/triggers: That one function. Owner becomes the migration role (`postgres` on
--                 Supabase), like the invitation functions of 0050 that read auth.users;
--                 app_foundation_reader cannot read it and is not given that right.
-- RLS/security:   No table grant or policy changes. A member of the selected workspace
--                 now sees the email address of that workspace's members, nobody else's.
--                 EXECUTE stays with app_api and app_foundation_reader, as in production.
-- Existing data:  Untouched.
-- Application:    MembershipOut.email (null before this migration).
-- Risk:           Low. One transaction: a caller sees the old or the new function.
-- Recovery:       DROP the function and create it again from 0001 (body, OWNER, REVOKE,
--                 GRANT EXECUTE TO app_api, app_foundation_reader), then restart the backend.
--
-- Migration created — not applied. Do not apply to any shared/staging/production
-- environment without the project owner's separate review and explicit authorization.

BEGIN;
SET LOCAL search_path = '';
SET LOCAL lock_timeout = '5s';

DO $preflight$
DECLARE
    f record;
BEGIN
    SELECT p.proowner, pg_catalog.pg_get_userbyid(p.proowner) AS owner INTO f
      FROM pg_catalog.pg_proc p
     WHERE p.oid = pg_catalog.to_regprocedure('public.app_list_workspace_members()');
    IF NOT FOUND THEN
        RAISE EXCEPTION '0061 expects public.app_list_workspace_members() (migration 0001)';
    END IF;
    IF NOT pg_catalog.pg_has_role(CURRENT_USER, f.proowner, 'USAGE') THEN
        RAISE EXCEPTION '0061 cannot replace app_list_workspace_members(): it is owned by %', f.owner;
    END IF;
    -- The new function runs as this role.
    IF NOT pg_catalog.has_column_privilege('auth.users', 'id', 'SELECT')
       OR NOT pg_catalog.has_column_privilege('auth.users', 'email', 'SELECT') THEN
        RAISE EXCEPTION '0061: % cannot read auth.users (id, email)', CURRENT_USER;
    END IF;
    IF NOT pg_catalog.has_function_privilege('public.app_current_workspace_id()', 'EXECUTE')
       OR NOT pg_catalog.has_function_privilege('public.app_current_workspace_role()', 'EXECUTE') THEN
        RAISE EXCEPTION '0061: % cannot run the workspace context functions', CURRENT_USER;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles
                    WHERE rolname = CURRENT_USER AND (rolbypassrls OR rolsuper)) THEN
        RAISE EXCEPTION '0061: % does not bypass row-level security, so it could not list members', CURRENT_USER;
    END IF;
END
$preflight$;

DROP FUNCTION public.app_list_workspace_members();

CREATE FUNCTION public.app_list_workspace_members()
RETURNS TABLE (
    membership_id uuid,
    user_id uuid,
    display_name text,
    role_code text,
    status text,
    version bigint,
    joined_at timestamptz,
    revoked_at timestamptz,
    email text
)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = ''
AS $function$
    SELECT membership.id, membership.user_id, profile.display_name,
           membership.role_code, membership.status, membership.version,
           membership.joined_at, membership.revoked_at, account.email::text
    FROM public.workspace_memberships AS membership
    JOIN public.profiles AS profile ON profile.id = membership.user_id
    LEFT JOIN auth.users AS account ON account.id = membership.user_id
    WHERE membership.workspace_id = public.app_current_workspace_id()
      AND public.app_current_workspace_role() IS NOT NULL
    ORDER BY membership.id;
$function$;

COMMENT ON FUNCTION public.app_list_workspace_members() IS
    'Selected-workspace directory for current active members, including retained revoked '
    'membership metadata and each member''s sign-in email (0061). Never returns private '
    'profile preferences.';

REVOKE ALL ON FUNCTION public.app_list_workspace_members()
    FROM PUBLIC, anon, authenticated, service_role;
GRANT EXECUTE ON FUNCTION public.app_list_workspace_members()
    TO app_api, app_foundation_reader;

DO $postflight$
DECLARE
    fn constant pg_catalog.regprocedure :=
        'public.app_list_workspace_members()'::pg_catalog.regprocedure;
    f record;
    others text;
BEGIN
    SELECT p.prosecdef, p.proconfig, p.provolatile INTO f
      FROM pg_catalog.pg_proc p WHERE p.oid = fn;
    IF NOT f.prosecdef OR f.provolatile <> 's'
       OR f.proconfig IS DISTINCT FROM ARRAY['search_path=""']::text[] THEN
        RAISE EXCEPTION '0061 postflight: % is not STABLE SECURITY DEFINER with an empty search_path', fn;
    END IF;
    SELECT pg_catalog.string_agg(r, ', ') INTO others
      FROM pg_catalog.unnest(ARRAY['app_api', 'app_foundation_reader']) AS r
     WHERE NOT pg_catalog.has_function_privilege(r, fn, 'EXECUTE');
    IF others IS NOT NULL THEN
        RAISE EXCEPTION '0061 postflight: % cannot run %', others, fn;
    END IF;
    SELECT pg_catalog.string_agg(r, ', ') INTO others
      FROM pg_catalog.unnest(ARRAY['anon', 'authenticated', 'service_role']) AS r
     WHERE pg_catalog.has_function_privilege(r, fn, 'EXECUTE');
    IF others IS NOT NULL THEN
        RAISE EXCEPTION '0061 postflight: % can run %', others, fn;
    END IF;
END
$postflight$;

COMMIT;
