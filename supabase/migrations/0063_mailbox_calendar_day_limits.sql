-- Mailbox daily limits count per calendar day (I-122, ADR-0019 amendment).
--
-- Migration review
--   Purpose:        A mailbox's daily limit starts again at local midnight in the
--                   workspace's timezone instead of covering a rolling 24 hours, so the
--                   random gaps of I-121 survive when the mailbox limit equals the
--                   campaign limit.
--   Creates:        nothing.
--   Modifies:       tenant_rate_policies: window_kind ROLLING -> CALENDAR_DAY on
--                   MAILBOX rows with a 24-hour window, and the comment on its
--                   timezone column. The default of window_kind stays ROLLING: the
--                   CHECK allows CALENDAR_DAY only with window_seconds = 86400, so the
--                   application names the kind when it adds a daily mailbox limit.
--   Deletes:        nothing.
--   Constraints/indexes/RLS/grants/functions/triggers: unchanged. 0005 already allows
--                   CALENDAR_DAY and its debit buckets. The touch trigger raises each
--                   changed row's version, as saving a limit does.
--   Existing data:  one row per mailbox changes in place: same id, limit and spacing, so
--                   capacity debits stay linked. Hourly, WORKSPACE and CAMPAIGN rows and
--                   all debits are untouched. A workspace without a timezone
--                   (NULL, every one in production) uses Asia/Kolkata. Redis needs no
--                   rebuild: both kinds count the same stored send times.
--   App impact:     deploy the I-122 code FIRST (worker-send and backend above all). It
--                   works with either kind, so before this migration it still counts 24
--                   rolling hours. The previous worker-send cannot send against the
--                   converted rows: it writes no day bucket, the debit CHECK refuses it.
--                   The previous backend would add a second, rolling row on a limit save.
--   Order:          after 0038. Do not re-run 0038 afterwards: it would add rolling rows.
--   Risk:           low. Short row locks; idempotent.
--   Rollback:       before rolling the code back:
--                     UPDATE public.tenant_rate_policies SET window_kind = 'ROLLING'
--                      WHERE kind = 'MAILBOX' AND window_kind = 'CALENDAR_DAY';
--
-- PREPARED ONLY. Do not apply to any shared/staging/production environment
-- without the project owner's separate review and explicit authorization.

BEGIN;
SET LOCAL search_path = '';
SET LOCAL lock_timeout = '10s';
-- Fail instead of silently skipping rows if this role does not bypass RLS.
SET LOCAL row_security = off;

DO $preflight$
BEGIN
    IF EXISTS (
        SELECT 1 FROM public.tenant_rate_policies r
          JOIN public.tenant_rate_policies d
            ON d.workspace_id = r.workspace_id AND d.mailbox_id = r.mailbox_id
           AND d.unit = r.unit AND d.window_seconds = r.window_seconds
         WHERE r.kind = 'MAILBOX' AND r.window_kind = 'ROLLING'
           AND d.kind = 'MAILBOX' AND d.window_kind = 'CALENDAR_DAY'
    ) THEN
        RAISE EXCEPTION '0063: a mailbox has both a rolling and a calendar-day limit; keep one first';
    END IF;
END;
$preflight$;

UPDATE public.tenant_rate_policies
   SET window_kind = 'CALENDAR_DAY'
 WHERE kind = 'MAILBOX' AND window_seconds = 86400 AND window_kind = 'ROLLING';

COMMENT ON COLUMN public.tenant_rate_policies.timezone IS
    'Unused. A CALENDAR_DAY limit resets at midnight in workspaces.defaults->>''timezone''.';

DO $postcondition$
BEGIN
    IF EXISTS (
        SELECT 1 FROM public.tenant_rate_policies
         WHERE kind = 'MAILBOX' AND window_seconds = 86400 AND window_kind <> 'CALENDAR_DAY'
    ) THEN
        RAISE EXCEPTION '0063 postcondition failed: a daily mailbox limit is still rolling';
    END IF;
END;
$postcondition$;

COMMIT;
