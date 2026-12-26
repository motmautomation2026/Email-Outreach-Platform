-- Let the inbox show each mailbox's sync status (GET /inbox/sync-status).
--
-- Migration:      0060_inbox_sync_status_read.sql
-- Purpose:        The endpoint reads public.mailbox_sync_states as app_api, which never
--                 had a grant or policy there, so it has always answered 500.
-- Order:          Independent of 0049-0059, and of the code: apply before or after the
--                 deploy. Until it is applied only this endpoint keeps failing.
-- Creates:        One RLS policy: mailbox_sync_states_api_select (SELECT).
-- Modifies:       Grants only: SELECT (workspace_id, mailbox_id, sync_scope, status,
--                 last_complete_at, failure_count) ON public.mailbox_sync_states
--                 TO app_api.
-- Deletes:        Nothing.
-- Constraints:    Unchanged.
-- Indexes:        None: read through mailbox_sync_states_scope_key
--                 (workspace_id, mailbox_id, sync_scope).
-- Functions/triggers: None.
-- RLS/security:   Same rule as mailboxes_api_select (0003): the caller's current
--                 workspace, with product.read. The provider cursor, leases, connection
--                 generation and subscription expiry stay unreadable, and app_api gets
--                 no write.
-- Idempotent:     Yes (policy dropped and recreated; GRANT is repeatable).
-- Existing data:  Untouched.
-- Application:    Inbox sync status only.
-- Locking:        Brief ACCESS EXCLUSIVE lock on public.mailbox_sync_states (policy
--                 DDL); gives up after 5 s instead of queueing behind a sync.
-- Risk:           Low.
-- Recovery:       DROP POLICY mailbox_sync_states_api_select ON public.mailbox_sync_states;
--                 REVOKE SELECT (workspace_id, mailbox_id, sync_scope, status,
--                 last_complete_at, failure_count) ON public.mailbox_sync_states
--                 FROM app_api;
--
-- Migration created — not applied. Do not apply to any shared/staging/production
-- environment without the project owner's separate review and explicit authorization.

BEGIN;
SET LOCAL search_path = '';
SET LOCAL lock_timeout = '5s';

DO $preflight$
BEGIN
    IF pg_catalog.to_regclass('public.mailbox_sync_states') IS NULL THEN
        RAISE EXCEPTION '0060 expects public.mailbox_sync_states (migration 0003)';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'app_api') THEN
        RAISE EXCEPTION '0060 expects role app_api';
    END IF;
END
$preflight$;

DROP POLICY IF EXISTS mailbox_sync_states_api_select ON public.mailbox_sync_states;
CREATE POLICY mailbox_sync_states_api_select ON public.mailbox_sync_states
FOR SELECT TO app_api
USING (workspace_id = (SELECT public.app_current_workspace_id())
       AND (SELECT public.app_has_permission('product.read')));
GRANT SELECT (workspace_id, mailbox_id, sync_scope, status, last_complete_at, failure_count)
    ON public.mailbox_sync_states TO app_api;

DO $postflight$
DECLARE
    readable text[];
BEGIN
    SELECT pg_catalog.array_agg(a.attname::text ORDER BY a.attname::text) INTO readable
      FROM pg_catalog.pg_attribute a
     WHERE a.attrelid = 'public.mailbox_sync_states'::pg_catalog.regclass
       AND a.attnum > 0 AND NOT a.attisdropped
       AND pg_catalog.has_column_privilege('app_api', a.attrelid, a.attnum, 'SELECT');
    IF readable IS DISTINCT FROM ARRAY['failure_count', 'last_complete_at', 'mailbox_id',
                                       'status', 'sync_scope', 'workspace_id'] THEN
        RAISE EXCEPTION '0060 postflight: app_api can read % of mailbox_sync_states', readable;
    END IF;
    IF pg_catalog.has_any_column_privilege('app_api', 'public.mailbox_sync_states', 'INSERT, UPDATE')
       OR pg_catalog.has_table_privilege('app_api', 'public.mailbox_sync_states', 'DELETE') THEN
        RAISE EXCEPTION '0060 postflight: app_api must not write mailbox_sync_states';
    END IF;
END
$postflight$;

COMMIT;
