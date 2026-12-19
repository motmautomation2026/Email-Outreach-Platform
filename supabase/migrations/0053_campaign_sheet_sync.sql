-- Campaign → Google Sheets sync (configs + run history). Forward migration per
-- CLAUDE.md/AGENTS.md. See docs/adr/0024-campaign-google-sheets-sync.md.
--
-- Migration review
--   Purpose:        store one Google Sheets sync config per campaign (sheet, tab, column
--                   mapping, status, schedule, lease) and a short history of its runs, with
--                   the RLS and column grants the API, the sync worker and the scheduler need.
--   Creates:        table campaign_sheet_syncs; table campaign_sheet_sync_runs; 3 indexes;
--                   9 RLS policies; table/column grants listed below.
--   Modifies:       nothing existing.   Deletes: nothing.
--   Constraints:    campaign_sheet_syncs: UNIQUE (workspace_id, campaign_id) (one config per
--                   campaign); composite tenant FK (workspace_id, campaign_id) -> campaigns
--                   ON DELETE CASCADE; created_by -> profiles; CHECKs on status vocabulary
--                   (ACTIVE|PAUSED|NEEDS_MAPPING|ERROR|STOPPED), spreadsheet id shape, tab name
--                   and header lengths, mapping is a JSON object <= 32 KiB, error text sizes,
--                   lease shape (owner and expiry set together), counters >= 0.
--                   campaign_sheet_sync_runs: composite FK (workspace_id, sync_id) -> config
--                   ON DELETE CASCADE; counters >= 0; finished >= started.
--                   CASCADE (not RESTRICT like most tables) so app_delete_campaign /
--                   app_purge_campaign / app_delete_workspace (0034/0035) keep working
--                   without being edited: deleting a campaign removes its sync config.
--   Indexes:        campaign_sheet_syncs_due_idx (next_sync_at) WHERE status IN
--                   ('ACTIVE','ERROR') for the scheduler's due discovery;
--                   campaign_sheet_sync_runs_sync_idx (workspace_id, sync_id, started_at) for
--                   history reads and the 90-day prune. The unique key serves campaign lookups.
--   RLS/security:   both tables ENABLE + FORCE RLS; ALL revoked from PUBLIC, anon,
--                   authenticated, service_role (0049 stance).
--                   app_api       SELECT config + runs with product.read (own workspace);
--                                 INSERT config with campaigns.draft, created_by = caller;
--                                 UPDATE config with campaigns.draft (mapping/status/schedule
--                                 columns only; never lease or run counters).
--                   app_worker_general  SELECT/UPDATE config in the bound workspace (lease,
--                                 status, schedule, error, counters; never mapping/sheet);
--                                 SELECT/INSERT/DELETE runs (DELETE = 90-day retention).
--                   app_scheduler SELECT of five columns (id, workspace_id, status,
--                                 next_sync_at, lease_expires_at) across tenants, read-only,
--                                 like the 0011/0045 discovery policies; it only names due
--                                 configs, the task does the workspace-scoped work. No
--                                 SECURITY DEFINER function is needed.
--                   No sheet contents, no Google credential and no lead data are stored.
--   Functions/triggers: none.
--   Existing data:  none touched (new empty tables).
--   App impact:     apply BEFORE deploying the backend/worker/scheduler that contain the
--                   sheets_sync module. Without it the sheet-sync endpoints fail with
--                   "relation does not exist" and the scheduler logs one error per minute;
--                   nothing else is affected.
--   Retention:      campaign_sheet_sync_runs keeps 90 days per config (pruned by the worker
--                   at the end of each run).
--   Risk:           low; additive. Cascade only removes sync rows when their campaign is
--                   hard-deleted, which already deletes everything of that campaign.
--   Rollback:       DROP TABLE public.campaign_sheet_sync_runs; DROP TABLE
--                   public.campaign_sheet_syncs; (loses configs and history only; sheets
--                   themselves are untouched).
--
-- PREPARED ONLY. Do not apply to any shared/staging/production environment
-- without the project owner's separate review and explicit authorization.

BEGIN;
SET LOCAL search_path = '';

DO $preflight$
BEGIN
    IF pg_catalog.to_regclass('public.campaigns') IS NULL
       OR pg_catalog.to_regclass('public.profiles') IS NULL THEN
        RAISE EXCEPTION '0053 requires 0001/0003 to already be applied';
    END IF;
    IF pg_catalog.to_regprocedure('public.app_has_permission(text)') IS NULL
       OR pg_catalog.to_regprocedure('public.app_current_workspace_id()') IS NULL
       OR pg_catalog.to_regprocedure('public.app_current_user_id()') IS NULL THEN
        RAISE EXCEPTION '0053 requires the app_* context functions (0001)';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'app_api')
       OR NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'app_worker_general')
       OR NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'app_scheduler') THEN
        RAISE EXCEPTION '0053 requires the app_api, app_worker_general and app_scheduler roles';
    END IF;
    IF pg_catalog.to_regclass('public.campaign_sheet_syncs') IS NOT NULL THEN
        RAISE EXCEPTION '0053 already applied: campaign_sheet_syncs exists';
    END IF;
END;
$preflight$;

CREATE TABLE public.campaign_sheet_syncs (
    id uuid DEFAULT pg_catalog.gen_random_uuid() CONSTRAINT campaign_sheet_syncs_pkey PRIMARY KEY,
    workspace_id uuid NOT NULL,
    campaign_id uuid NOT NULL,
    spreadsheet_id text NOT NULL,
    tab_name text NOT NULL,
    column_mapping jsonb NOT NULL DEFAULT '{}'::jsonb,
    campaign_column_header text NOT NULL DEFAULT 'OUTLY CAMPAIGN',
    status text NOT NULL DEFAULT 'ACTIVE',
    last_synced_at timestamptz,
    next_sync_at timestamptz,
    last_error_code text,
    last_error_message text,
    last_row_count integer NOT NULL DEFAULT 0,
    failure_count integer NOT NULL DEFAULT 0,
    lease_owner text,
    lease_expires_at timestamptz,
    version bigint NOT NULL DEFAULT 1,
    created_by uuid NOT NULL,
    created_at timestamptz NOT NULL DEFAULT pg_catalog.transaction_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT pg_catalog.transaction_timestamp(),
    CONSTRAINT campaign_sheet_syncs_campaign_fkey FOREIGN KEY (workspace_id, campaign_id)
        REFERENCES public.campaigns (workspace_id, id) ON UPDATE RESTRICT ON DELETE CASCADE,
    CONSTRAINT campaign_sheet_syncs_creator_fkey FOREIGN KEY (created_by)
        REFERENCES public.profiles (id) ON UPDATE RESTRICT ON DELETE RESTRICT,
    CONSTRAINT campaign_sheet_syncs_campaign_key UNIQUE (workspace_id, campaign_id),
    CONSTRAINT campaign_sheet_syncs_workspace_id_key UNIQUE (workspace_id, id),
    CONSTRAINT campaign_sheet_syncs_status_check
        CHECK (status IN ('ACTIVE', 'PAUSED', 'NEEDS_MAPPING', 'ERROR', 'STOPPED')),
    CONSTRAINT campaign_sheet_syncs_spreadsheet_id_check
        CHECK (spreadsheet_id ~ '^[A-Za-z0-9_-]{20,128}$'),
    CONSTRAINT campaign_sheet_syncs_tab_name_check
        CHECK (pg_catalog.char_length(tab_name) BETWEEN 1 AND 100),
    CONSTRAINT campaign_sheet_syncs_mapping_check CHECK (
        pg_catalog.jsonb_typeof(column_mapping) = 'object'
        AND pg_catalog.octet_length(pg_catalog.convert_to(column_mapping::text, 'UTF8')) <= 32768
    ),
    CONSTRAINT campaign_sheet_syncs_campaign_header_check
        CHECK (pg_catalog.char_length(campaign_column_header) BETWEEN 1 AND 200),
    CONSTRAINT campaign_sheet_syncs_error_check CHECK (
        (last_error_code IS NULL OR pg_catalog.char_length(last_error_code) BETWEEN 1 AND 100)
        AND (last_error_message IS NULL OR pg_catalog.char_length(last_error_message) <= 1000)
    ),
    CONSTRAINT campaign_sheet_syncs_lease_check CHECK (
        (lease_owner IS NULL) = (lease_expires_at IS NULL)
        AND (lease_owner IS NULL OR pg_catalog.char_length(lease_owner) BETWEEN 1 AND 200)
    ),
    CONSTRAINT campaign_sheet_syncs_counts_check CHECK (last_row_count >= 0 AND failure_count >= 0),
    CONSTRAINT campaign_sheet_syncs_version_check CHECK (version > 0)
);

CREATE INDEX campaign_sheet_syncs_due_idx ON public.campaign_sheet_syncs (next_sync_at)
    WHERE status IN ('ACTIVE', 'ERROR');

CREATE TABLE public.campaign_sheet_sync_runs (
    id uuid DEFAULT pg_catalog.gen_random_uuid() CONSTRAINT campaign_sheet_sync_runs_pkey PRIMARY KEY,
    workspace_id uuid NOT NULL,
    sync_id uuid NOT NULL,
    started_at timestamptz NOT NULL,
    finished_at timestamptz NOT NULL,
    rows_added integer NOT NULL DEFAULT 0,
    rows_updated integer NOT NULL DEFAULT 0,
    error_code text,
    error_message text,
    CONSTRAINT campaign_sheet_sync_runs_sync_fkey FOREIGN KEY (workspace_id, sync_id)
        REFERENCES public.campaign_sheet_syncs (workspace_id, id) ON UPDATE RESTRICT ON DELETE CASCADE,
    CONSTRAINT campaign_sheet_sync_runs_counts_check CHECK (rows_added >= 0 AND rows_updated >= 0),
    CONSTRAINT campaign_sheet_sync_runs_time_check CHECK (finished_at >= started_at),
    CONSTRAINT campaign_sheet_sync_runs_error_check CHECK (
        (error_code IS NULL OR pg_catalog.char_length(error_code) BETWEEN 1 AND 100)
        AND (error_message IS NULL OR pg_catalog.char_length(error_message) <= 1000)
    )
);

CREATE INDEX campaign_sheet_sync_runs_sync_idx
    ON public.campaign_sheet_sync_runs (workspace_id, sync_id, started_at);

ALTER TABLE public.campaign_sheet_syncs ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.campaign_sheet_syncs FORCE ROW LEVEL SECURITY;
ALTER TABLE public.campaign_sheet_sync_runs ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.campaign_sheet_sync_runs FORCE ROW LEVEL SECURITY;

REVOKE ALL PRIVILEGES ON TABLE public.campaign_sheet_syncs FROM PUBLIC, anon, authenticated, service_role;
REVOKE ALL PRIVILEGES ON TABLE public.campaign_sheet_sync_runs FROM PUBLIC, anon, authenticated, service_role;

-- API: read with product.read, write with campaigns.draft (D4).
CREATE POLICY campaign_sheet_syncs_api_select ON public.campaign_sheet_syncs
FOR SELECT TO app_api USING (
    workspace_id = (SELECT public.app_current_workspace_id())
    AND (SELECT public.app_has_permission('product.read'))
);
GRANT SELECT ON public.campaign_sheet_syncs TO app_api;

CREATE POLICY campaign_sheet_syncs_api_insert ON public.campaign_sheet_syncs
FOR INSERT TO app_api WITH CHECK (
    workspace_id = (SELECT public.app_current_workspace_id())
    AND (SELECT public.app_has_permission('campaigns.draft'))
    AND created_by = (SELECT public.app_current_user_id())
);
GRANT INSERT (id, workspace_id, campaign_id, spreadsheet_id, tab_name, column_mapping,
              campaign_column_header, status, next_sync_at, created_by)
    ON public.campaign_sheet_syncs TO app_api;

CREATE POLICY campaign_sheet_syncs_api_update ON public.campaign_sheet_syncs
FOR UPDATE TO app_api USING (
    workspace_id = (SELECT public.app_current_workspace_id())
    AND (SELECT public.app_has_permission('campaigns.draft'))
) WITH CHECK (
    workspace_id = (SELECT public.app_current_workspace_id())
    AND (SELECT public.app_has_permission('campaigns.draft'))
);
GRANT UPDATE (spreadsheet_id, tab_name, column_mapping, campaign_column_header, status,
              next_sync_at, last_error_code, last_error_message, failure_count, version,
              updated_at)
    ON public.campaign_sheet_syncs TO app_api;

CREATE POLICY campaign_sheet_sync_runs_api_select ON public.campaign_sheet_sync_runs
FOR SELECT TO app_api USING (
    workspace_id = (SELECT public.app_current_workspace_id())
    AND (SELECT public.app_has_permission('product.read'))
);
GRANT SELECT ON public.campaign_sheet_sync_runs TO app_api;

-- Sync worker: workspace-scoped (enter_worker_scope binds app.workspace_id).
CREATE POLICY campaign_sheet_syncs_worker_general_select ON public.campaign_sheet_syncs
FOR SELECT TO app_worker_general USING (workspace_id = (SELECT public.app_current_workspace_id()));
GRANT SELECT ON public.campaign_sheet_syncs TO app_worker_general;

CREATE POLICY campaign_sheet_syncs_worker_general_update ON public.campaign_sheet_syncs
FOR UPDATE TO app_worker_general
USING (workspace_id = (SELECT public.app_current_workspace_id()))
WITH CHECK (workspace_id = (SELECT public.app_current_workspace_id()));
GRANT UPDATE (status, lease_owner, lease_expires_at, last_synced_at, next_sync_at,
              last_error_code, last_error_message, last_row_count, failure_count, updated_at)
    ON public.campaign_sheet_syncs TO app_worker_general;

CREATE POLICY campaign_sheet_sync_runs_worker_general_select ON public.campaign_sheet_sync_runs
FOR SELECT TO app_worker_general USING (workspace_id = (SELECT public.app_current_workspace_id()));
GRANT SELECT ON public.campaign_sheet_sync_runs TO app_worker_general;

CREATE POLICY campaign_sheet_sync_runs_worker_general_insert ON public.campaign_sheet_sync_runs
FOR INSERT TO app_worker_general WITH CHECK (workspace_id = (SELECT public.app_current_workspace_id()));
GRANT INSERT (workspace_id, sync_id, started_at, finished_at, rows_added, rows_updated,
              error_code, error_message)
    ON public.campaign_sheet_sync_runs TO app_worker_general;

CREATE POLICY campaign_sheet_sync_runs_worker_general_delete ON public.campaign_sheet_sync_runs
FOR DELETE TO app_worker_general USING (workspace_id = (SELECT public.app_current_workspace_id()));
GRANT DELETE ON public.campaign_sheet_sync_runs TO app_worker_general;

-- Scheduler: cross-tenant, read-only discovery of due configs (0011/0045 pattern).
CREATE POLICY campaign_sheet_syncs_scheduler_discovery_select ON public.campaign_sheet_syncs
FOR SELECT TO app_scheduler USING (true);
GRANT SELECT (id, workspace_id, status, next_sync_at, lease_expires_at)
    ON public.campaign_sheet_syncs TO app_scheduler;

DO $postcondition$
BEGIN
    IF NOT pg_catalog.has_table_privilege('app_api', 'public.campaign_sheet_syncs', 'SELECT')
       OR NOT pg_catalog.has_column_privilege('app_api', 'public.campaign_sheet_syncs', 'column_mapping', 'UPDATE')
       OR pg_catalog.has_column_privilege('app_api', 'public.campaign_sheet_syncs', 'lease_owner', 'UPDATE') THEN
        RAISE EXCEPTION '0053 postcondition failed: app_api grants on campaign_sheet_syncs';
    END IF;
    IF NOT pg_catalog.has_column_privilege('app_worker_general', 'public.campaign_sheet_syncs', 'lease_owner', 'UPDATE')
       OR pg_catalog.has_column_privilege('app_worker_general', 'public.campaign_sheet_syncs', 'column_mapping', 'UPDATE')
       OR NOT pg_catalog.has_table_privilege('app_worker_general', 'public.campaign_sheet_sync_runs', 'DELETE') THEN
        RAISE EXCEPTION '0053 postcondition failed: app_worker_general grants';
    END IF;
    IF NOT pg_catalog.has_column_privilege('app_scheduler', 'public.campaign_sheet_syncs', 'next_sync_at', 'SELECT')
       OR pg_catalog.has_column_privilege('app_scheduler', 'public.campaign_sheet_syncs', 'spreadsheet_id', 'SELECT')
       OR pg_catalog.has_any_column_privilege('app_scheduler', 'public.campaign_sheet_syncs', 'UPDATE') THEN
        RAISE EXCEPTION '0053 postcondition failed: app_scheduler must only read the discovery columns';
    END IF;
    IF pg_catalog.has_any_column_privilege('anon', 'public.campaign_sheet_syncs', 'SELECT')
       OR pg_catalog.has_any_column_privilege('authenticated', 'public.campaign_sheet_syncs', 'SELECT')
       OR pg_catalog.has_any_column_privilege('anon', 'public.campaign_sheet_sync_runs', 'SELECT')
       OR pg_catalog.has_any_column_privilege('authenticated', 'public.campaign_sheet_sync_runs', 'SELECT') THEN
        RAISE EXCEPTION '0053 postcondition failed: Supabase client roles must not read sheet sync tables';
    END IF;
END;
$postcondition$;

COMMIT;
