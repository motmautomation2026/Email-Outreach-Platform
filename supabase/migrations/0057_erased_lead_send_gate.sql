-- Let the send worker see whether a campaign recipient's lead was erased (I-92).
--
-- Migration:      0057_erased_lead_send_gate.sql
-- Purpose:        Defence in depth for erasure (ADR-0015, I-92). The send gate now
--                 refuses a campaign message whose enrollment's lead has erased_at
--                 set, even if planning left an ACTIVE enrollment and a SCHEDULED
--                 message behind. The send role could not read leads at all.
-- Order:          Independent of 0049-0056. Apply before deploying the worker of this
--                 change. Without it the send worker logs
--                 ERASED_LEAD_SEND_CHECK_SKIPPED and still refuses erasure placeholder
--                 addresses (@erased.invalid), but not an erased lead whose address
--                 was kept because it is suppressed and the suppression is released.
-- Creates:        One RLS policy: leads_worker_send_select (SELECT, own workspace).
-- Modifies:       Grants only: SELECT (id, workspace_id, erased_at) ON public.leads
--                 TO app_worker_send. No name, address or profile column.
-- Deletes:        Nothing.
-- Constraints:    Unchanged.
-- Indexes:        None (lookup is by primary key).
-- Functions/triggers: None.
-- RLS/security:   Workspace-scoped like every other app_worker_send policy. Column
--                 grant keeps lead PII out of the send role.
-- Idempotent:     Yes (policy dropped and recreated; GRANT is repeatable).
-- Existing data:  Untouched.
-- Application:    Send worker only. API, planning and scheduler unaffected.
-- Locking:        Brief catalog lock on public.leads.
-- Risk:           Low. Read-only column grant to an internal role.
-- Recovery:       DROP POLICY leads_worker_send_select ON public.leads;
--                 REVOKE SELECT (id, workspace_id, erased_at) ON public.leads
--                 FROM app_worker_send;
--
-- Migration created — not applied. Do not apply to any shared/staging/production
-- environment without the project owner's separate review and explicit authorization.

BEGIN;
SET LOCAL search_path = '';

DO $preflight$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_attribute
        WHERE attrelid = 'public.leads'::pg_catalog.regclass AND attname = 'erased_at'
          AND NOT attisdropped
    ) THEN
        RAISE EXCEPTION '0057 expects public.leads.erased_at (migration 0033)';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'app_worker_send') THEN
        RAISE EXCEPTION '0057 expects role app_worker_send';
    END IF;
END
$preflight$;

DROP POLICY IF EXISTS leads_worker_send_select ON public.leads;
CREATE POLICY leads_worker_send_select ON public.leads
FOR SELECT TO app_worker_send USING (workspace_id = (SELECT public.app_current_workspace_id()));
GRANT SELECT (id, workspace_id, erased_at) ON public.leads TO app_worker_send;

DO $postflight$
BEGIN
    IF NOT pg_catalog.has_column_privilege('app_worker_send', 'public.leads', 'erased_at', 'SELECT') THEN
        RAISE EXCEPTION '0057 postflight: erased_at grant missing';
    END IF;
    IF pg_catalog.has_column_privilege('app_worker_send', 'public.leads', 'original_address', 'SELECT')
       OR pg_catalog.has_column_privilege('app_worker_send', 'public.leads', 'first_name', 'SELECT') THEN
        RAISE EXCEPTION '0057 postflight: app_worker_send must not read lead PII';
    END IF;
END
$postflight$;

COMMIT;
