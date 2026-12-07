-- Restore (unarchive) archived campaigns. Forward migration per CLAUDE.md/AGENTS.md.
-- See docs/adr/0023-restore-archived-campaigns.md. Requires 0034 (it replaces the
-- function 0034 last replaced). Never edit 0003/0034.
--
-- Migration review
--   Purpose:        let the API restore an ARCHIVED campaign: never activated -> DRAFT,
--                   activated -> PAUSED (never RUNNING/SCHEDULED). Archive cancels nothing,
--                   so only the campaign row changes; Resume does the rest (ADR-0020).
--   Creates:        nothing.
--   Modifies:       function app_guard_campaign_snapshot() (CREATE OR REPLACE; same
--                   signature, SECURITY DEFINER, search_path and erased_at bypass as 0034;
--                   owner kept as found: postgres on production, app_integrity_guard on
--                   a database built from the committed chain). Two changes only:
--                     1. ARCHIVED -> DRAFT is allowed when activation_id IS NULL and
--                        ARCHIVED -> PAUSED when activation_id IS NOT NULL; every other exit
--                        from ARCHIVED is still refused.
--                     2. previous_status is not overwritten when leaving ARCHIVED ('ARCHIVED'
--                        is not allowed there by campaigns_previous_status_check).
--                   Policy campaigns_api_update (ALTER POLICY, USING only): a campaigns.draft
--                   role may now reach a never-activated ARCHIVED row
--                   (status IN ('DRAFT','ARCHIVED') AND activation_id IS NULL), so a MEMBER
--                   can restore a draft it was allowed to archive. WITH CHECK is unchanged.
--   Deletes:        nothing.   Columns/constraints/indexes: none.
--   RLS/security:   the USING widening above. A MEMBER could already write that row into
--                   ARCHIVED; the backend still refuses edits of ARCHIVED campaigns
--                   (update_campaign) and the guard limits the status change. Activated
--                   campaigns stay campaigns.execute only. Grants unchanged.
--   Existing data:  none rewritten.
--   App impact:     POST /campaigns/{id}/unarchive needs this; apply BEFORE deploying it.
--                   Without it a restore fails with a database error and changes nothing.
--   Risk:           low; narrow guard rule, covered by backend/tests/test_campaign_unarchive_real_db.py.
--   Elevation:      the guard's current owner is recorded first and kept (CREATE OR REPLACE
--                   never changes it). Only if the migration user cannot already act as that
--                   owner (owner app_integrity_guard) does it take the role's membership for
--                   this transaction (GRANT ... WITH INHERIT TRUE, SET TRUE, as 0048) and
--                   revoke it before the postcondition. With owner postgres (production,
--                   2026-12-07 catalog check) nothing is granted. The postcondition asserts
--                   owner, SECURITY DEFINER and search_path are unchanged.
--   Rollback:       CREATE OR REPLACE the function with its 0034 body; ALTER POLICY
--                   campaigns_api_update USING its 0003 expression. Restored campaigns stay
--                   in DRAFT/PAUSED (valid states) and can be archived again.
--
-- PREPARED ONLY. Do not apply to any shared/staging/production environment
-- without the project owner's separate review and explicit authorization.

BEGIN;
SET LOCAL search_path = '';

DO $preflight$
BEGIN
    IF pg_catalog.strpos((
        SELECT p.prosrc FROM pg_catalog.pg_proc p
         WHERE p.oid = 'public.app_guard_campaign_snapshot()'::pg_catalog.regprocedure
    ), 'NEW.erased_at IS NOT NULL') = 0 THEN
        RAISE EXCEPTION '0052 requires 0034_workspace_delete.sql to already be applied';
    END IF;
    IF pg_catalog.strpos((
        SELECT p.prosrc FROM pg_catalog.pg_proc p
         WHERE p.oid = 'public.app_guard_campaign_snapshot()'::pg_catalog.regprocedure
    ), '0052 (ADR-0023)') > 0 THEN
        RAISE EXCEPTION '0052 already applied: app_guard_campaign_snapshot already allows restore';
    END IF;
END;
$preflight$;

-- Record the guard's owner, security mode and settings before replacing it.
CREATE TEMPORARY TABLE m0052_before ON COMMIT DROP AS
SELECT pg_catalog.pg_get_userbyid(p.proowner) AS owner, p.prosecdef, p.proconfig,
       NOT pg_catalog.pg_has_role(CURRENT_USER, p.proowner, 'USAGE') AS borrow
  FROM pg_catalog.pg_proc p
 WHERE p.oid = 'public.app_guard_campaign_snapshot()'::pg_catalog.regprocedure;

-- Temporary migration-only elevation, only when the migration user cannot already act
-- as the owner; revoked again before the postcondition.
DO $elevate$
DECLARE b record;
BEGIN
    SELECT * INTO STRICT b FROM pg_temp.m0052_before;
    IF b.borrow THEN
        EXECUTE pg_catalog.format('GRANT %I TO CURRENT_USER WITH INHERIT TRUE, SET TRUE', b.owner);
    END IF;
END;
$elevate$;

CREATE OR REPLACE FUNCTION public.app_guard_campaign_snapshot() RETURNS trigger
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = ''
AS $function$
DECLARE selected_status text;
BEGIN
    -- Bypass keyed on a column marker, not CURRENT_USER: this function is
    -- SECURITY DEFINER, so CURRENT_USER inside its body is always the
    -- function's owner, never the calling role --
    -- the CURRENT_USER-based idiom 0033 uses works only in its SECURITY
    -- INVOKER guards. Only app_erasure ever has UPDATE privilege on
    -- campaigns.erased_at (granted above), so NEW.erased_at being set is
    -- itself proof this statement came from app_delete_workspace, exactly
    -- the same marker app_guard_campaign_config (0033) already keys its own
    -- DELETE bypass on.
    IF TG_OP = 'UPDATE' AND NEW.erased_at IS NOT NULL THEN
        RETURN NEW;
    END IF;
    IF TG_OP = 'UPDATE' THEN
        IF OLD.activation_id IS NOT NULL AND
          (NEW.activation_id, NEW.activated_sequence_id, NEW.activated_audience_id, NEW.draft_sequence_id, NEW.draft_audience_id)
          IS DISTINCT FROM (OLD.activation_id, OLD.activated_sequence_id, OLD.activated_audience_id, OLD.draft_sequence_id, OLD.draft_audience_id) THEN
            RAISE EXCEPTION USING ERRCODE = '23514', MESSAGE = 'Activated audience and content cannot change';
        END IF;
        IF OLD.activation_id IS NOT NULL AND OLD.status <> 'PAUSED' AND
          (NEW.current_settings_id, NEW.start_at) IS DISTINCT FROM (OLD.current_settings_id, OLD.start_at) THEN
            RAISE EXCEPTION USING ERRCODE = '23514', MESSAGE = 'Pause before changing execution settings';
        END IF;
        IF (OLD.status = 'RUNNING' AND NEW.status = 'ARCHIVED') OR
           (OLD.status = 'COMPLETED' AND NEW.status NOT IN ('COMPLETED','ARCHIVED')) OR
           -- 0052 (ADR-0023): an ARCHIVED campaign may only be restored, to DRAFT
           -- when it was never activated and to PAUSED when it was.
           (OLD.status = 'ARCHIVED' AND NEW.status <> 'ARCHIVED' AND NOT COALESCE(
               (NEW.status = 'DRAFT' AND OLD.activation_id IS NULL)
               OR (NEW.status = 'PAUSED' AND OLD.activation_id IS NOT NULL), false)) THEN
            RAISE EXCEPTION USING ERRCODE = '23514', MESSAGE = 'Campaign requires pause or a new draft';
        END IF;
        -- 'ARCHIVED' is not a valid previous_status (campaigns_previous_status_check):
        -- a restore keeps the state the campaign had before it was archived.
        IF NEW.status IS DISTINCT FROM OLD.status AND OLD.status <> 'ARCHIVED' THEN
            NEW.previous_status := OLD.status;
        END IF;
    END IF;
    IF NEW.activation_id IS NOT NULL AND (TG_OP = 'INSERT' OR OLD.activation_id IS NULL) THEN
        SELECT status INTO STRICT selected_status FROM public.campaign_sequences
          WHERE workspace_id = NEW.workspace_id AND campaign_id = NEW.id AND id = NEW.activated_sequence_id FOR UPDATE;
        IF selected_status <> 'FROZEN' THEN RAISE EXCEPTION USING ERRCODE = '23514', MESSAGE = 'Activation requires frozen sequence'; END IF;
        SELECT status INTO STRICT selected_status FROM public.campaign_audiences
          WHERE workspace_id = NEW.workspace_id AND campaign_id = NEW.id AND id = NEW.activated_audience_id FOR UPDATE;
        IF selected_status <> 'READY' THEN RAISE EXCEPTION USING ERRCODE = '23514', MESSAGE = 'Activation requires ready audience'; END IF;
    END IF;
    RETURN NEW;
END;
$function$;

DO $restore$
DECLARE b record;
BEGIN
    SELECT * INTO STRICT b FROM pg_temp.m0052_before;
    IF b.borrow THEN
        EXECUTE pg_catalog.format('REVOKE %I FROM CURRENT_USER', b.owner);
    END IF;
END;
$restore$;

ALTER POLICY campaigns_api_update ON public.campaigns
USING (workspace_id = (SELECT public.app_current_workspace_id()) AND ((public.app_has_permission('campaigns.draft') AND status IN ('DRAFT','ARCHIVED') AND activation_id IS NULL) OR public.app_has_permission('campaigns.execute')));

DO $postcondition$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_proc p, pg_temp.m0052_before b
         WHERE p.oid = 'public.app_guard_campaign_snapshot()'::pg_catalog.regprocedure
           AND p.prosecdef
           AND p.prosecdef = b.prosecdef
           AND pg_catalog.pg_get_userbyid(p.proowner) = b.owner
           AND p.proconfig IS NOT DISTINCT FROM b.proconfig
           AND p.proconfig = ARRAY['search_path=""']
           AND pg_catalog.strpos(p.prosrc, '0052 (ADR-0023)') > 0
           AND pg_catalog.strpos(p.prosrc, 'NEW.erased_at IS NOT NULL') > 0
    ) THEN
        RAISE EXCEPTION '0052 postcondition failed: app_guard_campaign_snapshot is not the 0052 body with its previous owner, SECURITY DEFINER and search_path';
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_temp.m0052_before b
         WHERE b.borrow AND pg_catalog.pg_has_role(CURRENT_USER, b.owner, 'USAGE')
    ) THEN
        RAISE EXCEPTION '0052 postcondition failed: the temporary owner-role membership was not revoked';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_policy pol
         WHERE pol.polname = 'campaigns_api_update'
           AND pol.polrelid = 'public.campaigns'::pg_catalog.regclass
           AND pg_catalog.strpos(pg_catalog.pg_get_expr(pol.polqual, pol.polrelid), 'ARCHIVED') > 0
           AND pg_catalog.strpos(pg_catalog.pg_get_expr(pol.polwithcheck, pol.polrelid), 'ARCHIVED') > 0
    ) THEN
        RAISE EXCEPTION '0052 postcondition failed: campaigns_api_update does not reach never-activated ARCHIVED rows';
    END IF;
END;
$postcondition$;

COMMIT;
