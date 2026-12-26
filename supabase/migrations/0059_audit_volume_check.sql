-- Let the scheduler count audit rows per action, to alert on a flood (I-105).
--
-- Migration:      0059_audit_volume_check.sql
-- Purpose:        In December 2026 one action wrote 940,000 audit rows in four days
--                 and nobody was told. The scheduler now counts the last 24 hours per
--                 action once an hour and logs AUDIT_VOLUME_HIGH above 10,000. It
--                 could only insert audit rows so far, not read them.
-- Order:          Independent of 0049-0058. Before or after the scheduler of this
--                 change; without it the scheduler logs AUDIT_VOLUME_CHECK_SKIPPED
--                 once an hour and everything else works.
-- Creates:        One RLS policy: audit_events_scheduler_volume_select (SELECT).
-- Modifies:       Grants only: SELECT (action, recorded_at) ON public.audit_events
--                 TO app_scheduler.
-- Deletes:        Nothing. It does not remove the existing rows; that is
--                 backend/scripts/i105_audit_cleanup.py.
-- Constraints:    Unchanged.
-- Indexes:        None: an hourly count over a table of normal size.
-- Functions/triggers: None.
-- RLS/security:   Cross-tenant and read-only, like the scheduler's other discovery
--                 policies (0011, 0013, 0045). The column grant limits it to the
--                 action name and the time: no workspace, actor, target or state.
-- Idempotent:     Yes (policy dropped and recreated; GRANT is repeatable).
-- Existing data:  Untouched.
-- Application:    Scheduler only.
-- Locking:        Brief ACCESS EXCLUSIVE lock on public.audit_events (policy DDL).
-- Risk:           Low.
-- Recovery:       DROP POLICY audit_events_scheduler_volume_select ON public.audit_events;
--                 REVOKE SELECT (action, recorded_at) ON public.audit_events
--                 FROM app_scheduler;
--
-- Migration created — not applied. Do not apply to any shared/staging/production
-- environment without the project owner's separate review and explicit authorization.

BEGIN;
SET LOCAL search_path = '';

DO $preflight$
BEGIN
    IF pg_catalog.to_regclass('public.audit_events') IS NULL THEN
        RAISE EXCEPTION '0059 expects public.audit_events (migration 0005)';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'app_scheduler') THEN
        RAISE EXCEPTION '0059 expects role app_scheduler';
    END IF;
END
$preflight$;

DROP POLICY IF EXISTS audit_events_scheduler_volume_select ON public.audit_events;
CREATE POLICY audit_events_scheduler_volume_select ON public.audit_events
FOR SELECT TO app_scheduler USING (true);
GRANT SELECT (action, recorded_at) ON public.audit_events TO app_scheduler;

DO $postflight$
BEGIN
    IF NOT pg_catalog.has_column_privilege('app_scheduler', 'public.audit_events', 'recorded_at', 'SELECT') THEN
        RAISE EXCEPTION '0059 postflight: grant missing';
    END IF;
    IF pg_catalog.has_column_privilege('app_scheduler', 'public.audit_events', 'after_state', 'SELECT') THEN
        RAISE EXCEPTION '0059 postflight: app_scheduler must not read audit content';
    END IF;
END
$postflight$;

COMMIT;
