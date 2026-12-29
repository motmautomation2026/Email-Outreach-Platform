-- Refresh lead data in unsent emails (I-118, ADR-0026 section 8).
--
-- Migration review
--   Purpose:        Let the planning worker re-render an email that no provider was ever
--                   asked to send when the lead's values change, without a pause and
--                   resume. Until now only the post-resume reconcile could.
--   Creates:        nothing.
--   Modifies:       app_guard_message_snapshot: the 0058 body with one more way into the
--                   existing re-render exemption. All its pins stay (app_worker_general
--                   only; SCHEDULED or RETRY_SCHEDULED; never claimed, no transport id, no
--                   live attempt; destination, sender, thread and render time fixed). New:
--                   with app.lead_refresh = 'on' the campaign may be SCHEDULED, RUNNING or
--                   PAUSED at any generation, and the due time and generation must not
--                   change. The app.reconcile rule is unchanged.
--   Deletes:        nothing.
--   Constraints/indexes/RLS/grants: unchanged.
--   Functions:      owner, SECURITY INVOKER and settings unchanged (postcondition).
--   Existing data:  none touched.
--   App impact:     the previous code never sets app.lead_refresh, so the migration alone
--                   changes nothing. The new worker without it refreshes the frozen
--                   values, leaves the emails until the next resume, and logs
--                   LEAD_REFRESH_RENDER_SKIPPED reason=migration_0062_missing.
--   Order:          after 0058; 0056 is needed for any refresh to have an effect.
--   Risk:           low. Transactional function replacement, no table lock.
--   Rollback:       CREATE OR REPLACE app_guard_message_snapshot with the 0058 body.
--
-- PREPARED ONLY. Do not apply to any shared/staging/production environment
-- without the project owner's separate review and explicit authorization.

BEGIN;
SET LOCAL search_path = '';

DO $preflight$
BEGIN
    IF pg_catalog.strpos((
        SELECT p.prosrc FROM pg_catalog.pg_proc p
         WHERE p.oid = 'public.app_guard_message_snapshot()'::pg_catalog.regprocedure
    ), 'NEW.cc_addresses') = 0 THEN
        RAISE EXCEPTION '0062 requires 0058 to already be applied';
    END IF;
END;
$preflight$;

CREATE TEMPORARY TABLE m0062_before ON COMMIT DROP AS
SELECT pg_catalog.pg_get_userbyid(p.proowner) AS owner, p.prosecdef, p.proconfig
  FROM pg_catalog.pg_proc p
 WHERE p.oid = 'public.app_guard_message_snapshot()'::pg_catalog.regprocedure;

CREATE OR REPLACE FUNCTION public.app_guard_message_snapshot() RETURNS trigger
LANGUAGE plpgsql VOLATILE SECURITY INVOKER SET search_path = ''
AS $function$
DECLARE
    exempt boolean := false;
BEGIN
    IF OLD.rendered_at IS NOT NULL AND
       (NEW.content_subject, NEW.content_body_html, NEW.content_digest, NEW.renderer_version, NEW.rendered_at,
        NEW.frozen_destination, NEW.frozen_sender_address, NEW.frozen_sender_name, NEW.reply_to_message_id,
        NEW.cc_addresses, NEW.bcc_addresses)
       IS DISTINCT FROM
       (OLD.content_subject, OLD.content_body_html, OLD.content_digest, OLD.renderer_version, OLD.rendered_at,
        OLD.frozen_destination, OLD.frozen_sender_address, OLD.frozen_sender_name, OLD.reply_to_message_id,
        OLD.cc_addresses, OLD.bcc_addresses) THEN
        -- 0058 (ADR-0027): CC/BCC are content. Erasure clears them and the reconcile
        -- re-render refreshes them; neither exemption below pins them.
        -- Erasure may replace the recipient-specific parts of the snapshot, and
        -- nothing else: the timing, renderer, sender identity and thread stay fixed.
        -- (COALESCE: an unset custom setting is NULL, and NOT NULL would skip the
        -- RAISE below -- every exemption must fail closed.)
        exempt := COALESCE(
            CURRENT_USER = 'app_erasure'
            AND COALESCE(pg_catalog.current_setting('app.erasure', true), '') = 'on'
            AND NEW.rendered_at IS NOT DISTINCT FROM OLD.rendered_at
            AND NEW.renderer_version = OLD.renderer_version
            AND NEW.frozen_sender_address IS NOT DISTINCT FROM OLD.frozen_sender_address
            AND NEW.frozen_sender_name IS NOT DISTINCT FROM OLD.frozen_sender_name
            AND NEW.reply_to_message_id IS NOT DISTINCT FROM OLD.reply_to_message_id,
            false);
        -- ADR-0020: after a resume the reconcile pass re-renders a message that no
        -- provider has ever been asked to send, so edited content reaches it. Only
        -- the subject/body/digest may change, and only while the campaign is
        -- RUNNING at a newer schedule_generation than the message.
        -- 0062 (I-118): a lead-data refresh may do the same, for a message with the
        -- same pins, while the campaign is live; it never moves the message in time.
        IF NOT exempt THEN
            exempt := COALESCE(
                CURRENT_USER = 'app_worker_general'
                AND OLD.status IN ('SCHEDULED', 'RETRY_SCHEDULED')
                AND NEW.status = OLD.status
                AND OLD.rfc_message_id IS NULL
                AND OLD.dispatch_origin IS NULL
                AND NEW.rendered_at IS NOT DISTINCT FROM OLD.rendered_at
                AND NEW.renderer_version = OLD.renderer_version
                AND NEW.frozen_destination IS NOT DISTINCT FROM OLD.frozen_destination
                AND NEW.frozen_sender_address IS NOT DISTINCT FROM OLD.frozen_sender_address
                AND NEW.frozen_sender_name IS NOT DISTINCT FROM OLD.frozen_sender_name
                AND NEW.reply_to_message_id IS NOT DISTINCT FROM OLD.reply_to_message_id
                AND NOT EXISTS (
                    SELECT 1 FROM public.message_attempts a
                     WHERE a.workspace_id = OLD.workspace_id AND a.message_id = OLD.id
                       AND a.evidence_state IN ('PREPARED', 'ACCEPTED', 'UNKNOWN')
                )
                AND EXISTS (
                    SELECT 1 FROM public.campaigns c
                     WHERE c.workspace_id = OLD.workspace_id AND c.id = OLD.campaign_id
                       AND ((COALESCE(pg_catalog.current_setting('app.reconcile', true), '') = 'on'
                             AND c.status = 'RUNNING'
                             AND c.schedule_generation > OLD.schedule_generation)
                         OR (COALESCE(pg_catalog.current_setting('app.lead_refresh', true), '') = 'on'
                             AND c.status IN ('SCHEDULED', 'RUNNING', 'PAUSED')
                             AND NEW.due_at IS NOT DISTINCT FROM OLD.due_at
                             AND NEW.schedule_generation = OLD.schedule_generation))
                ),
                false);
        END IF;
        IF NOT exempt THEN
            RAISE EXCEPTION USING ERRCODE = '23514', MESSAGE = 'Rendered message snapshot is immutable';
        END IF;
    END IF;
    IF OLD.status IN ('SENT','FAILED','SKIPPED','CANCELLED') AND NEW.status <> OLD.status THEN
        RAISE EXCEPTION USING ERRCODE = '23514', MESSAGE = 'Terminal message cannot be reopened';
    END IF;
    IF OLD.rfc_message_id IS NOT NULL AND NEW.rfc_message_id IS DISTINCT FROM OLD.rfc_message_id THEN
        RAISE EXCEPTION USING ERRCODE = '23514', MESSAGE = 'Transport correlation identity is immutable';
    END IF;
    RETURN NEW;
END;
$function$;

DO $postcondition$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_temp.m0062_before b
          JOIN pg_catalog.pg_proc p
            ON p.oid = 'public.app_guard_message_snapshot()'::pg_catalog.regprocedure
         WHERE pg_catalog.pg_get_userbyid(p.proowner) = b.owner
           AND p.prosecdef = b.prosecdef
           AND p.proconfig IS NOT DISTINCT FROM b.proconfig
           AND pg_catalog.strpos(p.prosrc, 'app.lead_refresh') > 0
           AND pg_catalog.strpos(p.prosrc, 'app.reconcile') > 0
    ) THEN
        RAISE EXCEPTION '0062 postcondition failed: owner, security mode, settings or body differ';
    END IF;
END;
$postcondition$;

COMMIT;
