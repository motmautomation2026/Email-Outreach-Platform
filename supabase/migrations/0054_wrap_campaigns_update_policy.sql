-- Re-wrap the permission checks of campaigns_api_update (0047 regression from 0052).
--
-- Migration:      0054_wrap_campaigns_update_policy.sql
-- Purpose:        0047 made every policy call app_has_permission(...) once per statement
--                 by wrapping it as `(SELECT public.app_has_permission(..))`. 0052
--                 (applied in production 2026-12-09) re-set campaigns_api_update's USING
--                 with both calls bare again, so an API UPDATE of campaigns pays one
--                 function call per row it reads. Caught by
--                 backend/tests/test_rls_permission_wrap_real_db.py. 0052 is applied, so
--                 it is not edited; this forward migration restores the wrapping.
-- Order:          After 0052 (and 0053; independent of it).
-- Creates:        Nothing.
-- Modifies:       Policy campaigns_api_update ON public.campaigns, USING only: the
--                 expression 0052 set, with the two calls wrapped:
--                   workspace_id = (SELECT public.app_current_workspace_id())
--                   AND (((SELECT public.app_has_permission('campaigns.draft'))
--                         AND status IN ('DRAFT','ARCHIVED') AND activation_id IS NULL)
--                        OR (SELECT public.app_has_permission('campaigns.execute')))
--                 Name, command, roles and WITH CHECK are untouched.
-- Deletes:        Nothing.
-- Constraints/Indexes/Functions/Triggers/Grants: none changed.
-- RLS/security:   The access rule is unchanged; only when the function runs changes
--                 (its inputs, the app.* settings and the role, cannot change inside a
--                 statement). The migration proves it: with the wrappers removed, the
--                 stored USING must equal the one it replaced, else it raises and
--                 nothing changes. That also refuses to run over a policy someone has
--                 changed since 0052.
-- Postcondition:  No policy in schema public calls app_has_permission( unwrapped.
-- Idempotent:     Yes. A second run sets the same expression and passes the same checks.
-- Existing data:  Untouched. No rows are read or written.
-- Application:    No code change. Same rows allowed; campaign updates get cheaper.
-- Locking:        ALTER POLICY takes a short ACCESS EXCLUSIVE lock on public.campaigns.
--                 lock_timeout 5 s (as 0047): if a long transaction holds the table the
--                 migration fails cleanly with nothing changed; retry at a quiet moment.
-- Risk:           Very low. One metadata change, transactional, self-verifying.
-- Recovery:       Restore 0052's form:
--                   ALTER POLICY campaigns_api_update ON public.campaigns
--                   USING (workspace_id = (SELECT public.app_current_workspace_id()) AND
--                     ((public.app_has_permission('campaigns.draft') AND status IN
--                     ('DRAFT','ARCHIVED') AND activation_id IS NULL) OR
--                     public.app_has_permission('campaigns.execute')));
-- Needs:          0052. The migration user must own (or be a member of the owner of)
--                 public.campaigns, as for 0047 and 0052.
--
-- PREPARED ONLY. Do not apply to any shared/staging/production environment
-- without the project owner's separate review and explicit authorization.

BEGIN;
SET LOCAL search_path = '';
SET LOCAL lock_timeout = '5s';

DO $preflight$
BEGIN
    IF NOT pg_catalog.pg_has_role(
        pg_catalog.current_user(),
        (SELECT c.relowner FROM pg_catalog.pg_class c WHERE c.oid = 'public.campaigns'::pg_catalog.regclass),
        'MEMBER'
    ) THEN
        RAISE EXCEPTION '0054: current user does not own public.campaigns; nothing changed';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_policy pol
         WHERE pol.polname = 'campaigns_api_update'
           AND pol.polrelid = 'public.campaigns'::pg_catalog.regclass
           AND pg_catalog.strpos(pg_catalog.pg_get_expr(pol.polqual, pol.polrelid), 'ARCHIVED') > 0
    ) THEN
        RAISE EXCEPTION '0054 requires 0052_campaign_unarchive.sql to already be applied';
    END IF;
END;
$preflight$;

CREATE TEMPORARY TABLE m0054_before ON COMMIT DROP AS
SELECT pg_catalog.pg_get_expr(pol.polqual, pol.polrelid) AS qual,
       pg_catalog.pg_get_expr(pol.polwithcheck, pol.polrelid) AS wcheck
  FROM pg_catalog.pg_policy pol
 WHERE pol.polname = 'campaigns_api_update'
   AND pol.polrelid = 'public.campaigns'::pg_catalog.regclass;

ALTER POLICY campaigns_api_update ON public.campaigns
USING (workspace_id = (SELECT public.app_current_workspace_id()) AND (((SELECT public.app_has_permission('campaigns.draft')) AND status IN ('DRAFT','ARCHIVED') AND activation_id IS NULL) OR (SELECT public.app_has_permission('campaigns.execute'))));

DO $postcondition$
DECLARE
    -- A wrapped call prints as `( SELECT public.app_has_permission(...) AS app_has_permission)`.
    wrapper_re CONSTANT text :=
        '\( SELECT (public\.app_has_permission\(''[a-z._]+''::text\)) AS app_has_permission\)';
    b record;
    now_qual text;
    now_check text;
    still_bare integer;
BEGIN
    SELECT * INTO STRICT b FROM pg_temp.m0054_before;
    SELECT pg_catalog.pg_get_expr(pol.polqual, pol.polrelid),
           pg_catalog.pg_get_expr(pol.polwithcheck, pol.polrelid)
      INTO STRICT now_qual, now_check
      FROM pg_catalog.pg_policy pol
     WHERE pol.polname = 'campaigns_api_update'
       AND pol.polrelid = 'public.campaigns'::pg_catalog.regclass;

    IF pg_catalog.regexp_replace(now_qual, wrapper_re, '\1', 'g')
       IS DISTINCT FROM pg_catalog.regexp_replace(b.qual, wrapper_re, '\1', 'g') THEN
        RAISE EXCEPTION '0054: campaigns_api_update USING differs from the 0052 rule (was: %)', b.qual;
    END IF;
    IF now_check IS DISTINCT FROM b.wcheck THEN
        RAISE EXCEPTION '0054: campaigns_api_update WITH CHECK changed';
    END IF;

    SELECT pg_catalog.count(*) INTO still_bare
      FROM pg_catalog.pg_policy p
      JOIN pg_catalog.pg_class c ON c.oid = p.polrelid
     WHERE c.relnamespace = 'public'::pg_catalog.regnamespace
       AND (   pg_catalog.regexp_replace(
                   COALESCE(pg_catalog.pg_get_expr(p.polqual, p.polrelid), ''),
                   wrapper_re, '', 'g') ~ 'app_has_permission\('
            OR pg_catalog.regexp_replace(
                   COALESCE(pg_catalog.pg_get_expr(p.polwithcheck, p.polrelid), ''),
                   wrapper_re, '', 'g') ~ 'app_has_permission\(');
    IF still_bare <> 0 THEN
        RAISE EXCEPTION '0054: % policies still call app_has_permission per row', still_bare;
    END IF;
END;
$postcondition$;

COMMIT;
