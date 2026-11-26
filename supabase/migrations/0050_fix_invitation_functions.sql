-- Fix the two invitation commands from 0018 that can never succeed (I-62).
-- Forward migration per CLAUDE.md/AGENTS.md. Never edit 0018: it is applied.
-- Requires 0018. Apply AFTER 0049 (EXECUTE lock-down): its postcondition that no Supabase
-- client role can execute these functions only holds once 0049 has revoked those grants.
-- No ordering dependency on 0048 or the ADR-0022 code.
--
-- Migration review
--   Purpose:        app_create_workspace_invitation and app_accept_workspace_invitation
--                   fail on every PostgreSQL, so TeamService falls back to direct SQL
--                   after a ROLLBACK that also drops SET LOCAL ROLE app_api: those
--                   writes run as the connection's login role (on Supabase `postgres`:
--                   BYPASSRLS, owner of every table), outside RLS. This makes the
--                   functions work so that fallback can be removed later.
--   Bugs fixed:     1. create: pg_catalog.trim(text) does not exist (TRIM is SQL
--                      syntax; the function is pg_catalog.btrim).
--                   2. create + accept: RETURNS TABLE columns are PL/pgSQL variables,
--                      so unqualified column names that match them (workspace_id,
--                      invited_email, status, created_at, role_code) are ambiguous and
--                      raise 42702. Every such reference is now table-qualified.
--                   Nothing else changes: same signatures, checks, error codes,
--                   writes and audit rows. app_revoke_workspace_invitation already works
--                   and is not touched.
--   Creates:        nothing.
--   Modifies:       bodies of public.app_create_workspace_invitation(text, text, text,
--                   timestamptz) and public.app_accept_workspace_invitation(text).
--                   CREATE OR REPLACE keeps each function's owner, ACL, SECURITY
--                   DEFINER and search_path ('' is restated in the definition).
--   Deletes:        nothing.
--   Constraints / indexes / RLS:  none changed.
--   Functions/triggers:  the two functions above only.
--   Existing data:  none touched.
--   Owner:          kept as it is. Production (recorded 2026-10-08) has these owned by
--                   `postgres`, which runs the migration and can replace them. Where the
--                   owner is still 0018's intended app_foundation_reader, the migration
--                   user is given that role (WITH INHERIT, SET) only for this
--                   transaction, the 0018 pattern, and loses it again before COMMIT. A
--                   WARNING is raised if the owner lacks what the bodies need (that owner
--                   is app_foundation_reader, which has no grants for them: a separate,
--                   pre-existing issue this migration does not change).
--   Application:    none required. The current code keeps its fallbacks and simply
--                   stops needing them; they are removed in a later change, after this
--                   is applied in production.
--   Risk:           low. Two function bodies; the transaction is atomic and the
--                   postconditions abort it if owner, security mode, search_path or
--                   grants are not as before.
--   Rollback:       re-run the two CREATE OR REPLACE statements from 0018 (restores the
--                   broken bodies; the code falls back as before).

BEGIN;
SET LOCAL search_path = '';

DO $preflight$
BEGIN
    IF pg_catalog.to_regprocedure('public.app_create_workspace_invitation(text, text, text, timestamptz)') IS NULL
       OR pg_catalog.to_regprocedure('public.app_accept_workspace_invitation(text)') IS NULL THEN
        RAISE EXCEPTION '0050 requires 0018_team_notifications_admin.sql to already be applied';
    END IF;
END;
$preflight$;

-- Remember owners and ACLs so the postconditions can prove nothing else changed.
CREATE TEMPORARY TABLE m0050_before ON COMMIT DROP AS
SELECT p.oid, p.proowner, p.proacl::text AS acl
FROM pg_catalog.pg_proc AS p
WHERE p.oid IN (
    'public.app_create_workspace_invitation(text, text, text, timestamptz)'::pg_catalog.regprocedure,
    'public.app_accept_workspace_invitation(text)'::pg_catalog.regprocedure
);

-- Only when the migration user cannot already act as the owner (0018 pattern).
DO $elevate$
DECLARE
    owner_name text;
BEGIN
    FOR owner_name IN
        SELECT DISTINCT pg_catalog.pg_get_userbyid(b.proowner) FROM m0050_before AS b
    LOOP
        IF NOT pg_catalog.pg_has_role(CURRENT_USER, owner_name, 'USAGE') THEN
            EXECUTE pg_catalog.format('GRANT %I TO CURRENT_USER WITH INHERIT TRUE, SET TRUE', owner_name);
            PERFORM pg_catalog.set_config('m0050.elevated', owner_name, true);
        END IF;
    END LOOP;
END;
$elevate$;

CREATE OR REPLACE FUNCTION public.app_create_workspace_invitation(
    p_invited_email text,
    p_role_code text,
    p_token_digest text,
    p_expires_at timestamptz
)
RETURNS TABLE (
    invitation_id uuid,
    workspace_id uuid,
    inviter_id uuid,
    invited_email text,
    role_code text,
    status text,
    expires_at timestamptz,
    created_at timestamptz
)
LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = ''
AS $function$
DECLARE
    actor uuid;
    ws_id uuid;
    clean_email text;
    new_id uuid;
    new_created_at timestamptz;
BEGIN
    actor := public.app_current_user_id();
    ws_id := public.app_current_workspace_id();

    IF actor IS NULL OR ws_id IS NULL THEN
        RAISE EXCEPTION USING ERRCODE = '28000',
            MESSAGE = 'Authentication and active workspace context required';
    END IF;

    IF NOT public.app_has_permission('team.manage') THEN
        RAISE EXCEPTION USING ERRCODE = '42501',
            MESSAGE = 'Only workspace owners may manage team invitations';
    END IF;

    IF p_role_code NOT IN ('ADMIN', 'MANAGER', 'MEMBER', 'VIEWER') THEN
        RAISE EXCEPTION USING ERRCODE = '22023',
            MESSAGE = 'Invitations cannot grant the OWNER role';
    END IF;

    clean_email := pg_catalog.lower(pg_catalog.btrim(p_invited_email));
    IF clean_email IS NULL OR pg_catalog.char_length(clean_email) NOT BETWEEN 3 AND 320 OR clean_email !~ '@' THEN
        RAISE EXCEPTION USING ERRCODE = '22023',
            MESSAGE = 'A valid email address is required';
    END IF;

    -- Check if invitee is already an active member of this workspace
    IF EXISTS (
        SELECT 1
        FROM public.workspace_memberships AS m
        JOIN auth.users AS u ON u.id = m.user_id
        WHERE m.workspace_id = ws_id
          AND pg_catalog.lower(u.email) = clean_email
          AND m.status = 'ACTIVE'
    ) THEN
        RAISE EXCEPTION USING ERRCODE = '23505',
            MESSAGE = 'User is already an active member of this workspace';
    END IF;

    -- If a pending invite exists for this email, revoke it first (resend replaces token)
    UPDATE public.workspace_invitations AS wi
    SET status = 'REVOKED', revoked_at = pg_catalog.statement_timestamp()
    WHERE wi.workspace_id = ws_id
      AND wi.invited_email = clean_email
      AND wi.status = 'PENDING';

    INSERT INTO public.workspace_invitations AS wi (
        workspace_id,
        inviter_id,
        invited_email,
        role_code,
        token_digest,
        status,
        expires_at
    ) VALUES (
        ws_id,
        actor,
        clean_email,
        p_role_code,
        p_token_digest,
        'PENDING',
        p_expires_at
    )
    RETURNING wi.id, wi.created_at INTO new_id, new_created_at;

    -- Durable tenant audit event
    INSERT INTO public.audit_events (
        workspace_id,
        actor_kind,
        actor_id,
        action,
        target_type,
        target_id,
        after_state
    ) VALUES (
        ws_id,
        'USER',
        actor,
        'invitation.created',
        'workspace_invitation',
        new_id,
        pg_catalog.json_build_object(
            'invited_email', clean_email,
            'role_code', p_role_code,
            'expires_at', p_expires_at
        )::jsonb
    );

    RETURN QUERY
    SELECT new_id, ws_id, actor, clean_email, p_role_code, 'PENDING'::text, p_expires_at, new_created_at;
END;
$function$;

CREATE OR REPLACE FUNCTION public.app_accept_workspace_invitation(
    p_token_digest text
)
RETURNS TABLE (
    workspace_id uuid,
    membership_id uuid,
    role_code text,
    workspace_name text
)
LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = ''
AS $function$
DECLARE
    actor uuid;
    actor_email text;
    inv public.workspace_invitations%ROWTYPE;
    target_ws public.workspaces%ROWTYPE;
    existing_mem public.workspace_memberships%ROWTYPE;
    res_mem_id uuid;
    res_role text;
BEGIN
    actor := public.app_current_user_id();
    IF actor IS NULL THEN
        RAISE EXCEPTION USING ERRCODE = '28000',
            MESSAGE = 'Accepting an invitation requires an authenticated session';
    END IF;

    -- Resolve caller's email safely from auth.users
    SELECT u.email INTO actor_email
    FROM auth.users AS u
    WHERE u.id = actor;

    IF actor_email IS NULL THEN
        RAISE EXCEPTION USING ERRCODE = '28000',
            MESSAGE = 'Authenticated user has no verified email address';
    END IF;

    -- Look up invitation by digest
    SELECT * INTO inv
    FROM public.workspace_invitations AS wi
    WHERE wi.token_digest = p_token_digest
    FOR UPDATE;

    IF inv.id IS NULL THEN
        RAISE EXCEPTION USING ERRCODE = '02000',
            MESSAGE = 'Invitation token not found';
    END IF;

    IF inv.status <> 'PENDING' THEN
        RAISE EXCEPTION USING ERRCODE = '22023',
            MESSAGE = 'Invitation is no longer pending';
    END IF;

    IF inv.expires_at <= pg_catalog.statement_timestamp() THEN
        UPDATE public.workspace_invitations AS wi
        SET status = 'EXPIRED'
        WHERE wi.id = inv.id;
        RAISE EXCEPTION USING ERRCODE = '22023',
            MESSAGE = 'Invitation has expired';
    END IF;

    -- Verify caller matches invited email
    IF pg_catalog.lower(actor_email) <> inv.invited_email THEN
        RAISE EXCEPTION USING ERRCODE = '42501',
            MESSAGE = 'This invitation was sent to a different email address';
    END IF;

    SELECT * INTO target_ws
    FROM public.workspaces AS w
    WHERE w.id = inv.workspace_id;

    -- Handle existing membership if user was previously revoked
    SELECT * INTO existing_mem
    FROM public.workspace_memberships AS wm
    WHERE wm.workspace_id = inv.workspace_id AND wm.user_id = actor
    FOR UPDATE;

    IF existing_mem.id IS NOT NULL THEN
        IF existing_mem.status = 'ACTIVE' THEN
            -- Already member: mark invitation accepted and return existing
            res_mem_id := existing_mem.id;
            res_role := existing_mem.role_code;
        ELSE
            -- Reactivate previously revoked membership
            UPDATE public.workspace_memberships AS wm
            SET status = 'ACTIVE',
                role_code = inv.role_code,
                revoked_at = NULL,
                updated_at = pg_catalog.statement_timestamp()
            WHERE wm.id = existing_mem.id
            RETURNING wm.id, wm.role_code INTO res_mem_id, res_role;
        END IF;
    ELSE
        -- Insert new membership
        INSERT INTO public.workspace_memberships AS wm (
            workspace_id,
            user_id,
            role_code,
            status
        ) VALUES (
            inv.workspace_id,
            actor,
            inv.role_code,
            'ACTIVE'
        )
        RETURNING wm.id, wm.role_code INTO res_mem_id, res_role;
    END IF;

    -- Mark invitation as accepted
    UPDATE public.workspace_invitations AS wi
    SET status = 'ACCEPTED',
        accepted_membership_id = res_mem_id,
        accepted_at = pg_catalog.statement_timestamp(),
        updated_at = pg_catalog.statement_timestamp()
    WHERE wi.id = inv.id;

    -- Audit record
    INSERT INTO public.audit_events (
        workspace_id,
        actor_kind,
        actor_id,
        action,
        target_type,
        target_id,
        after_state
    ) VALUES (
        inv.workspace_id,
        'USER',
        actor,
        'invitation.accepted',
        'workspace_membership',
        res_mem_id,
        pg_catalog.json_build_object(
            'invitation_id', inv.id,
            'role_code', res_role
        )::jsonb
    );

    RETURN QUERY
    SELECT inv.workspace_id, res_mem_id, res_role, target_ws.name;
END;
$function$;

DO $revoke_elevation$
DECLARE
    owner_name text := pg_catalog.current_setting('m0050.elevated', true);
BEGIN
    IF owner_name IS NOT NULL AND owner_name <> '' THEN
        EXECUTE pg_catalog.format('REVOKE %I FROM CURRENT_USER', owner_name);
    END IF;
END;
$revoke_elevation$;

DO $postcondition$
DECLARE
    f record;
BEGIN
    FOR f IN
        SELECT p.oid::pg_catalog.regprocedure AS sig, p.prosecdef, p.proconfig, p.prosrc,
               p.proowner, p.proacl::text AS acl, b.proowner AS owner_before, b.acl AS acl_before
        FROM pg_catalog.pg_proc AS p
        JOIN m0050_before AS b ON b.oid = p.oid
    LOOP
        IF f.proowner <> f.owner_before THEN
            RAISE EXCEPTION '0050 postcondition failed: owner of % changed', f.sig;
        END IF;
        IF NOT f.prosecdef THEN
            RAISE EXCEPTION '0050 postcondition failed: % is not SECURITY DEFINER', f.sig;
        END IF;
        IF f.proconfig IS DISTINCT FROM ARRAY['search_path=""']::text[] THEN
            RAISE EXCEPTION '0050 postcondition failed: % search_path is %', f.sig, f.proconfig;
        END IF;
        IF f.acl IS DISTINCT FROM f.acl_before THEN
            RAISE EXCEPTION '0050 postcondition failed: privileges on % changed', f.sig;
        END IF;
        IF NOT pg_catalog.has_function_privilege('app_api', f.sig, 'EXECUTE') THEN
            RAISE EXCEPTION '0050 postcondition failed: app_api cannot execute %', f.sig;
        END IF;
        IF pg_catalog.has_function_privilege('anon', f.sig, 'EXECUTE')
           OR pg_catalog.has_function_privilege('authenticated', f.sig, 'EXECUTE')
           OR pg_catalog.has_function_privilege('service_role', f.sig, 'EXECUTE') THEN
            RAISE EXCEPTION '0050 postcondition failed: % is executable by a Supabase client role', f.sig;
        END IF;
        IF f.prosrc LIKE '%pg_catalog.trim(%' THEN
            RAISE EXCEPTION '0050 postcondition failed: % still calls pg_catalog.trim', f.sig;
        END IF;
        -- Not fatal: a pre-existing owner problem this migration does not change.
        IF NOT pg_catalog.has_function_privilege(f.proowner, 'public.app_has_permission(text)', 'EXECUTE')
           OR NOT pg_catalog.has_schema_privilege(f.proowner, 'auth', 'USAGE') THEN
            RAISE WARNING '0050: owner % of % lacks EXECUTE on app_has_permission or USAGE on schema auth; the function will still fail',
                pg_catalog.pg_get_userbyid(f.proowner), f.sig;
        END IF;
    END LOOP;
    IF (SELECT pg_catalog.count(*) FROM m0050_before) <> 2 THEN
        RAISE EXCEPTION '0050 postcondition failed: expected two functions';
    END IF;
END;
$postcondition$;

COMMIT;
