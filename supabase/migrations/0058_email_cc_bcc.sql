-- CC and BCC on campaign emails (I-96). Forward migration per CLAUDE.md/AGENTS.md.
-- See docs/adr/0027-cc-bcc-campaign-emails.md. Apply BEFORE deploying the code that uses
-- these columns. Requires 0033, 0048 and 0052 (it replaces functions they last defined).
--
-- Migration review
--   Purpose:        Store CC/BCC configuration on campaigns (all email steps) and per step
--                   (INHERIT / REPLACE / NONE), the per-campaign "a participant's reply stops
--                   the lead" switch, and the CC/BCC resolved for each rendered message.
--   Creates:        campaigns.email_cc, campaigns.email_bcc (text[] NOT NULL DEFAULT '{}'),
--                   campaigns.stop_on_participant_reply (boolean NOT NULL DEFAULT true);
--                   sequence_steps.email_cc_mode (text NOT NULL DEFAULT 'INHERIT'),
--                   sequence_steps.email_cc, sequence_steps.email_bcc (text[] DEFAULT '{}');
--                   messages.cc_addresses, messages.bcc_addresses (text[] DEFAULT '{}').
--   Modifies:       app_guard_message_snapshot (CC/BCC are part of the immutable rendered
--                   snapshot; erasure and the paused-edit reconcile may change them like
--                   the body); app_guard_campaign_snapshot (campaign CC/BCC and the reply
--                   switch change only in DRAFT or PAUSED, like execution settings);
--                   app_erase_recipient_records (erasure clears a lead's messages' CC/BCC,
--                   which a variable may have filled with the lead's own data). Each body
--                   is the previous definition with only those lines added.
--   Deletes:        nothing.
--   Constraints:    *_cc_count_check / *_bcc_count_check: at most 5 entries, no NULL entry,
--                   at most 2000 characters joined; sequence_steps_email_cc_mode_check.
--                   Every row gets the constant defaults, which satisfy them.
--   Indexes:        none (read with their row only).
--   RLS/security:   no policy changes; the tables keep their workspace RLS. Column grants:
--                   app_api INSERT/UPDATE on the campaign and step columns (as 0048/0055);
--                   app_worker_general INSERT/UPDATE and app_api INSERT (test sends) on the
--                   message columns; app_erasure UPDATE on the message columns. Every role
--                   that reads these tables has a table-level SELECT grant.
--   Functions:      the three above; owners, SECURITY mode and settings are unchanged
--                   (checked in the postcondition). The migration user borrows an owner
--                   role only when it cannot already act as it, and revokes it again.
--   Existing data:  none rewritten. ADD COLUMN with constant defaults is metadata-only.
--                   Every existing campaign, step and message reads as "no CC/BCC", and
--                   the code then builds byte-identical messages and digests (ADR-0027 D14).
--   App impact:     code deployed before this migration fails on unknown columns; this
--                   migration before the code changes nothing visible.
--   Risk:           low. Brief ACCESS EXCLUSIVE locks on campaigns, sequence_steps and
--                   messages for the metadata-only ADD COLUMNs; function replacement is
--                   transactional.
--   Rollback:       restore the three functions from 0048, 0052 and 0033 (CREATE OR REPLACE
--                   with those bodies), then DROP the eight columns. Only after the code
--                   that uses them is rolled back.
--
-- PREPARED ONLY. Do not apply to any shared/staging/production environment
-- without the project owner's separate review and explicit authorization.

BEGIN;
SET LOCAL search_path = '';

DO $preflight$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_catalog.pg_attribute
         WHERE attrelid = 'public.messages'::pg_catalog.regclass
           AND attname = 'cc_addresses' AND NOT attisdropped
    ) THEN
        RAISE EXCEPTION '0058 already applied: messages.cc_addresses exists';
    END IF;
    IF pg_catalog.strpos((
        SELECT p.prosrc FROM pg_catalog.pg_proc p
         WHERE p.oid = 'public.app_guard_campaign_snapshot()'::pg_catalog.regprocedure
    ), '0052 (ADR-0023)') = 0
       OR pg_catalog.strpos((
        SELECT p.prosrc FROM pg_catalog.pg_proc p
         WHERE p.oid = 'public.app_guard_message_snapshot()'::pg_catalog.regprocedure
    ), 'reply_to_message_id') = 0
       OR pg_catalog.to_regprocedure('public.app_erase_recipient_records(uuid,uuid,uuid)') IS NULL THEN
        RAISE EXCEPTION '0058 requires 0033, 0048 and 0052 to already be applied';
    END IF;
END;
$preflight$;

ALTER TABLE public.campaigns
    ADD COLUMN email_cc text[] NOT NULL DEFAULT '{}'
        CONSTRAINT campaigns_email_cc_count_check CHECK (
            pg_catalog.cardinality(email_cc) <= 5
            AND pg_catalog.array_position(email_cc, NULL) IS NULL
            AND pg_catalog.length(pg_catalog.array_to_string(email_cc, ',')) <= 2000),
    ADD COLUMN email_bcc text[] NOT NULL DEFAULT '{}'
        CONSTRAINT campaigns_email_bcc_count_check CHECK (
            pg_catalog.cardinality(email_bcc) <= 5
            AND pg_catalog.array_position(email_bcc, NULL) IS NULL
            AND pg_catalog.length(pg_catalog.array_to_string(email_bcc, ',')) <= 2000),
    ADD COLUMN stop_on_participant_reply boolean NOT NULL DEFAULT true;

ALTER TABLE public.sequence_steps
    ADD COLUMN email_cc_mode text NOT NULL DEFAULT 'INHERIT'
        CONSTRAINT sequence_steps_email_cc_mode_check
        CHECK (email_cc_mode IN ('INHERIT', 'REPLACE', 'NONE')),
    ADD COLUMN email_cc text[] NOT NULL DEFAULT '{}'
        CONSTRAINT sequence_steps_email_cc_count_check CHECK (
            pg_catalog.cardinality(email_cc) <= 5
            AND pg_catalog.array_position(email_cc, NULL) IS NULL
            AND pg_catalog.length(pg_catalog.array_to_string(email_cc, ',')) <= 2000),
    ADD COLUMN email_bcc text[] NOT NULL DEFAULT '{}'
        CONSTRAINT sequence_steps_email_bcc_count_check CHECK (
            pg_catalog.cardinality(email_bcc) <= 5
            AND pg_catalog.array_position(email_bcc, NULL) IS NULL
            AND pg_catalog.length(pg_catalog.array_to_string(email_bcc, ',')) <= 2000);

ALTER TABLE public.messages
    ADD COLUMN cc_addresses text[] NOT NULL DEFAULT '{}'
        CONSTRAINT messages_cc_count_check CHECK (
            pg_catalog.cardinality(cc_addresses) <= 5
            AND pg_catalog.array_position(cc_addresses, NULL) IS NULL
            AND pg_catalog.length(pg_catalog.array_to_string(cc_addresses, ',')) <= 2000),
    ADD COLUMN bcc_addresses text[] NOT NULL DEFAULT '{}'
        CONSTRAINT messages_bcc_count_check CHECK (
            pg_catalog.cardinality(bcc_addresses) <= 5
            AND pg_catalog.array_position(bcc_addresses, NULL) IS NULL
            AND pg_catalog.length(pg_catalog.array_to_string(bcc_addresses, ',')) <= 2000);

GRANT INSERT (email_cc, email_bcc, stop_on_participant_reply) ON public.campaigns TO app_api;
GRANT UPDATE (email_cc, email_bcc, stop_on_participant_reply) ON public.campaigns TO app_api;
GRANT INSERT (email_cc_mode, email_cc, email_bcc) ON public.sequence_steps TO app_api;
GRANT UPDATE (email_cc_mode, email_cc, email_bcc) ON public.sequence_steps TO app_api;
GRANT INSERT (cc_addresses, bcc_addresses) ON public.messages TO app_worker_general;
GRANT UPDATE (cc_addresses, bcc_addresses) ON public.messages TO app_worker_general;
GRANT INSERT (cc_addresses, bcc_addresses) ON public.messages TO app_api;
GRANT UPDATE (cc_addresses, bcc_addresses) ON public.messages TO app_erasure;

-- Record each replaced function's owner, security mode and settings.
CREATE TEMPORARY TABLE m0058_before ON COMMIT DROP AS
SELECT p.oid::pg_catalog.regprocedure::text AS sig,
       pg_catalog.pg_get_userbyid(p.proowner) AS owner, p.prosecdef, p.proconfig,
       NOT pg_catalog.pg_has_role(CURRENT_USER, p.proowner, 'USAGE') AS borrow
  FROM pg_catalog.pg_proc p
 WHERE p.oid IN ('public.app_guard_message_snapshot()'::pg_catalog.regprocedure,
                 'public.app_guard_campaign_snapshot()'::pg_catalog.regprocedure,
                 'public.app_erase_recipient_records(uuid,uuid,uuid)'::pg_catalog.regprocedure);

-- Temporary migration-only elevation, only when the migration user cannot already act
-- as an owner; revoked again before the postcondition.
DO $elevate$
DECLARE o text;
BEGIN
    FOR o IN SELECT DISTINCT owner FROM pg_temp.m0058_before WHERE borrow LOOP
        EXECUTE pg_catalog.format('GRANT %I TO CURRENT_USER WITH INHERIT TRUE, SET TRUE', o);
    END LOOP;
END;
$elevate$;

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
        IF NOT exempt THEN
            exempt := COALESCE(
                CURRENT_USER = 'app_worker_general'
                AND COALESCE(pg_catalog.current_setting('app.reconcile', true), '') = 'on'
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
                       AND c.status = 'RUNNING'
                       AND c.schedule_generation > OLD.schedule_generation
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
        -- 0058 (ADR-0027 D11): campaign CC/BCC is content, editable in DRAFT and PAUSED.
        IF OLD.activation_id IS NOT NULL AND OLD.status <> 'PAUSED' AND
          (NEW.email_cc, NEW.email_bcc, NEW.stop_on_participant_reply)
          IS DISTINCT FROM (OLD.email_cc, OLD.email_bcc, OLD.stop_on_participant_reply) THEN
            RAISE EXCEPTION USING ERRCODE = '23514', MESSAGE = 'Pause before changing CC/BCC';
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

CREATE OR REPLACE FUNCTION public.app_erase_recipient_records(p_workspace uuid, p_campaign uuid, p_lead uuid)
RETURNS jsonb
LANGUAGE plpgsql VOLATILE SECURITY INVOKER SET search_path = ''
AS $function$
DECLARE
    n bigint;
    counts jsonb := '{}'::jsonb;
    erased_digest text := pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to('erased', 'UTF8')), 'hex');
    enr uuid[];
    mem uuid[];
    msgs uuid[];
    inb uuid[];
BEGIN
    IF p_campaign IS NULL AND p_lead IS NULL THEN
        RAISE EXCEPTION USING ERRCODE = '22023', MESSAGE = 'erasure:invalid';
    END IF;
    PERFORM pg_catalog.set_config('app.erasure', 'on', true);

    enr := ARRAY(
        SELECT e.id FROM public.campaign_enrollments AS e
        WHERE e.workspace_id = p_workspace
          AND (p_campaign IS NULL OR e.campaign_id = p_campaign)
          AND (p_lead IS NULL OR e.lead_id = p_lead));
    mem := ARRAY(
        SELECT m.id FROM public.campaign_audience_members AS m
        WHERE m.workspace_id = p_workspace
          AND (p_campaign IS NULL OR m.campaign_id = p_campaign)
          AND (p_lead IS NULL OR m.lead_id = p_lead));
    msgs := ARRAY(
        SELECT m.id FROM public.messages AS m
        WHERE m.workspace_id = p_workspace AND m.enrollment_id = ANY (enr));

    -- Work that is already leased or has an unresolved provider attempt must be
    -- reconciled first; erasure never declares it unsent (MESSAGE_STATE_MACHINE).
    IF EXISTS (
        SELECT 1 FROM public.messages AS m
        WHERE m.workspace_id = p_workspace AND m.id = ANY (msgs)
          AND m.status IN ('QUEUED', 'SENDING', 'RETRY_SCHEDULED', 'UNKNOWN_OUTCOME')
    ) OR EXISTS (
        SELECT 1 FROM public.message_attempts AS a
        WHERE a.workspace_id = p_workspace AND a.message_id = ANY (msgs)
          AND a.evidence_state IN ('PREPARED', 'UNKNOWN')
    ) THEN
        RAISE EXCEPTION USING ERRCODE = '55006', MESSAGE = 'erasure:in_flight',
            DETAIL = 'A send is in flight or unresolved. Try again once it has been reconciled.';
    END IF;

    -- Stop everything that has not been sent.
    UPDATE public.messages SET status = 'SKIPPED', terminal_reason = 'erased'
    WHERE workspace_id = p_workspace AND id = ANY (msgs) AND status IN ('PLANNED', 'SCHEDULED');
    GET DIAGNOSTICS n = ROW_COUNT;
    counts := counts || pg_catalog.jsonb_build_object('messages_cancelled', n);

    UPDATE public.message_generations
    SET state = 'SUPERSEDED', completed_at = pg_catalog.transaction_timestamp(),
        lease_owner = NULL, lease_expires_at = NULL
    WHERE workspace_id = p_workspace AND enrollment_id = ANY (enr) AND state = 'PENDING';

    -- One statement per enrollment: stop it if it is still running, and replace
    -- the destination first, because the message-destination guard compares
    -- rendered messages against it.
    UPDATE public.campaign_enrollments
    SET state = CASE WHEN state = 'ACTIVE' THEN 'STOPPED' ELSE state END,
        stop_reason = CASE WHEN state = 'ACTIVE' THEN 'ERASED' ELSE stop_reason END,
        next_step_id = CASE WHEN state = 'ACTIVE' THEN NULL ELSE next_step_id END,
        frozen_destination = 'erased-' || id::text || '@erased.invalid',
        frozen_variables = '{}'::jsonb,
        version = version + 1
    WHERE workspace_id = p_workspace AND id = ANY (enr);
    GET DIAGNOSTICS n = ROW_COUNT;
    counts := counts || pg_catalog.jsonb_build_object('enrollments_redacted', n);

    UPDATE public.messages AS m
    SET content_subject = '[erased]', content_body_html = '[erased]', content_digest = erased_digest,
        frozen_destination = 'erased-' || m.enrollment_id::text || '@erased.invalid',
        -- 0058 (ADR-0027 D15): a variable CC/BCC may hold the lead's own data.
        cc_addresses = '{}', bcc_addresses = '{}'
    WHERE m.workspace_id = p_workspace AND m.id = ANY (msgs) AND m.rendered_at IS NOT NULL;
    GET DIAGNOSTICS n = ROW_COUNT;
    counts := counts || pg_catalog.jsonb_build_object('messages_redacted', n);

    UPDATE public.message_events SET detail = NULL
    WHERE workspace_id = p_workspace AND message_id = ANY (msgs) AND detail IS NOT NULL;

    UPDATE public.campaign_audience_members SET frozen_variables = '{}'::jsonb
    WHERE workspace_id = p_workspace AND id = ANY (mem);
    GET DIAGNOSTICS n = ROW_COUNT;
    counts := counts || pg_catalog.jsonb_build_object('audience_members_redacted', n);

    UPDATE public.personalization_previews
    SET subject = CASE WHEN state = 'OK' THEN '[erased]' END,
        body_html = CASE WHEN state = 'OK' THEN '[erased]' END,
        facts = NULL, research_summary = NULL
    WHERE workspace_id = p_workspace AND audience_member_id = ANY (mem);

    UPDATE public.message_generations SET personalization_facts = NULL, angle = NULL
    WHERE workspace_id = p_workspace AND enrollment_id = ANY (enr);

    inb := ARRAY(
        SELECT l.inbound_message_id FROM public.inbound_outreach_links AS l
        WHERE l.workspace_id = p_workspace AND l.outbound_message_id = ANY (msgs)
        UNION
        SELECT o.inbound_message_id FROM public.recipient_outcomes AS o
        WHERE o.workspace_id = p_workspace AND o.enrollment_id = ANY (enr)
          AND o.inbound_message_id IS NOT NULL);
    UPDATE public.inbound_messages
    SET participants = '{}'::jsonb, subject = NULL, content_text = NULL
    WHERE workspace_id = p_workspace AND id = ANY (inb);
    GET DIAGNOSTICS n = ROW_COUNT;
    counts := counts || pg_catalog.jsonb_build_object('replies_redacted', n);

    RETURN counts;
END;
$function$;

DO $restore$
DECLARE o text;
BEGIN
    FOR o IN SELECT DISTINCT owner FROM pg_temp.m0058_before WHERE borrow LOOP
        EXECUTE pg_catalog.format('REVOKE %I FROM CURRENT_USER', o);
    END LOOP;
END;
$restore$;

DO $postcondition$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_temp.m0058_before b
          JOIN pg_catalog.pg_proc p ON p.oid = b.sig::pg_catalog.regprocedure
         WHERE pg_catalog.pg_get_userbyid(p.proowner) <> b.owner
            OR p.prosecdef <> b.prosecdef
            OR p.proconfig IS DISTINCT FROM b.proconfig
    ) THEN
        RAISE EXCEPTION '0058 postcondition failed: a replaced function changed owner, security mode or settings';
    END IF;
    IF pg_catalog.strpos((SELECT p.prosrc FROM pg_catalog.pg_proc p
         WHERE p.oid = 'public.app_guard_message_snapshot()'::pg_catalog.regprocedure), 'NEW.cc_addresses') = 0
       OR pg_catalog.strpos((SELECT p.prosrc FROM pg_catalog.pg_proc p
         WHERE p.oid = 'public.app_guard_campaign_snapshot()'::pg_catalog.regprocedure), 'Pause before changing CC/BCC') = 0
       OR pg_catalog.strpos((SELECT p.prosrc FROM pg_catalog.pg_proc p
         WHERE p.oid = 'public.app_erase_recipient_records(uuid,uuid,uuid)'::pg_catalog.regprocedure), 'cc_addresses') = 0 THEN
        RAISE EXCEPTION '0058 postcondition failed: a replaced function body is not in place';
    END IF;
    IF NOT pg_catalog.has_column_privilege('app_api', 'public.campaigns', 'email_cc', 'UPDATE')
       OR NOT pg_catalog.has_column_privilege('app_api', 'public.sequence_steps', 'email_cc_mode', 'UPDATE')
       OR NOT pg_catalog.has_column_privilege('app_worker_general', 'public.messages', 'cc_addresses', 'INSERT')
       OR NOT pg_catalog.has_column_privilege('app_erasure', 'public.messages', 'bcc_addresses', 'UPDATE')
       OR pg_catalog.has_column_privilege('app_worker_send', 'public.messages', 'cc_addresses', 'UPDATE')
       OR pg_catalog.has_column_privilege('app_api', 'public.messages', 'cc_addresses', 'UPDATE') THEN
        RAISE EXCEPTION '0058 postcondition failed: column grants are not as intended';
    END IF;
END;
$postcondition$;

COMMIT;
