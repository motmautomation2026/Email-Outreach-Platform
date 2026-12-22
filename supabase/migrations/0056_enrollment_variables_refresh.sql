-- Let the planning worker refresh an enrollment's merge values (I-87, ADR-0026 §6).
--
-- Migration:      0056_enrollment_variables_refresh.sql
-- Purpose:        Emails render from campaign_enrollments.frozen_variables, a snapshot
--                 of the lead taken at capture. For STANDARD campaigns the worker now
--                 refreshes that snapshot from the current lead (only when the lead's
--                 contact_revision moved past the captured one) before it renders
--                 unsent emails: first emails (RENDER), the post-resume reconcile and
--                 follow-ups (progression). Sent messages are never re-rendered.
-- Order:          Independent of 0049-0055. Apply before deploying the worker of
--                 this change; without it the worker logs
--                 ENROLLMENT_VARIABLES_REFRESH_SKIPPED and keeps captured values.
-- Creates:        Nothing.
-- Modifies:       Grants only: UPDATE (frozen_variables) ON public.campaign_enrollments
--                 TO app_worker_general.
-- Deletes:        Nothing.
-- Constraints:    Unchanged. campaign_enrollments_frozen_variables_check (object,
--                 size cap) still applies to every refresh; the worker stays under
--                 16384 bytes.
-- Indexes:        None.
-- Functions/triggers: None changed. app_guard_enrollment_snapshot is BEFORE INSERT
--                 only, so it still binds the snapshot at enrollment; app_touch_row
--                 bumps version/updated_at on the refresh as on any update.
-- RLS/security:   The role already has SELECT/UPDATE on this table under the
--                 workspace-scoped RLS policies; this adds one column. The value is
--                 derived from the same workspace's lead row. app_api is unchanged.
-- Idempotent:     Yes (GRANT is repeatable).
-- Existing data:  Untouched. Rows change only when the worker later refreshes them.
-- Application:    Worker (RENDER, reconcile, progression). The API is unaffected.
-- Locking:        GRANT takes a brief lock on the table's catalog entry.
-- Risk:           Low. One column grant to an internal role.
-- Recovery:       REVOKE UPDATE (frozen_variables) ON public.campaign_enrollments
--                 FROM app_worker_general;  (the worker then keeps captured values)
--
-- Migration created — not applied. Do not apply to any shared/staging/production
-- environment without the project owner's separate review and explicit authorization.

BEGIN;
SET LOCAL search_path = '';

DO $preflight$
BEGIN
    IF pg_catalog.to_regclass('public.campaign_enrollments') IS NULL THEN
        RAISE EXCEPTION '0056 expects public.campaign_enrollments';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'app_worker_general') THEN
        RAISE EXCEPTION '0056 expects role app_worker_general';
    END IF;
END
$preflight$;

GRANT UPDATE (frozen_variables) ON public.campaign_enrollments TO app_worker_general;

DO $postflight$
BEGIN
    IF NOT pg_catalog.has_column_privilege(
        'app_worker_general', 'public.campaign_enrollments', 'frozen_variables', 'UPDATE'
    ) THEN
        RAISE EXCEPTION '0056 postflight: grant missing';
    END IF;
END
$postflight$;

COMMIT;
