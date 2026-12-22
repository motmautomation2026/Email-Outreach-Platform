-- Editing mode of an email step: the visual editor or HTML kept exactly (I-88).
-- Forward migration per CLAUDE.md/AGENTS.md. See docs/adr/0025-lossless-email-html.md.
-- Apply BEFORE deploying the code that saves this column. Independent of 0049-0054.
--
-- Migration review
--   Purpose:        Store with each step whether it is edited in the visual editor (VISUAL)
--                   or as HTML (HTML), so HTML-mode content is never reopened in, and
--                   rewritten by, the visual editor.
--   Creates:        sequence_steps.email_editor_mode (text NOT NULL DEFAULT 'VISUAL');
--                   constraint sequence_steps_email_editor_mode_check
--                   (email_editor_mode IN ('VISUAL', 'HTML')).
--   Modifies:       nothing else. No function, trigger or policy changes.
--   Deletes:        nothing.
--   Constraints:    the CHECK above. Validated under the ADD COLUMN; every row gets the
--                   constant default, which satisfies it.
--   Indexes:        none (the column is only read with its step).
--   RLS/security:   no policy changes. Column grants: app_api INSERT/UPDATE
--                   (email_editor_mode) on sequence_steps, like email_same_thread (0048).
--                   Every role that reads sequence_steps has a table-level SELECT grant,
--                   which covers the new column.
--   Functions/triggers: none changed. app_guard_frozen_sequence_steps already lets content
--                   columns change on a PAUSED campaign's steps and refuses every change on
--                   other FROZEN sequences, which now includes this column. That is what we
--                   want: the mode is part of the step's editable content.
--   Existing data:  none rewritten. ADD COLUMN with a constant DEFAULT is metadata-only;
--                   every existing step reads as VISUAL, exactly how the editor treats it
--                   today (it still opens HTML that the visual editor cannot reproduce as
--                   HTML). WAIT steps also read VISUAL; the value is ignored for them.
--   App impact:     the sequence API reads and writes the column; the frozen sequence
--                   digest does not include it (the mode does not change what is sent).
--                   Code deployed before this migration fails to save steps (unknown
--                   column); this migration before the code changes nothing visible.
--   Risk:           low. ADD COLUMN takes a brief ACCESS EXCLUSIVE lock on sequence_steps
--                   (metadata-only, no rewrite).
--   Rollback:       ALTER TABLE public.sequence_steps DROP COLUMN email_editor_mode;
--                   (drops the constraint and grants with it). Only after the code that
--                   uses the column is rolled back.
--
-- PREPARED ONLY. Do not apply to any shared/staging/production environment
-- without the project owner's separate review and explicit authorization.

BEGIN;
SET LOCAL search_path = '';

DO $preflight$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_catalog.pg_attribute
         WHERE attrelid = 'public.sequence_steps'::pg_catalog.regclass
           AND attname = 'email_editor_mode' AND NOT attisdropped
    ) THEN
        RAISE EXCEPTION '0055 already applied: sequence_steps.email_editor_mode exists';
    END IF;
END;
$preflight$;

ALTER TABLE public.sequence_steps
    ADD COLUMN email_editor_mode text NOT NULL DEFAULT 'VISUAL'
        CONSTRAINT sequence_steps_email_editor_mode_check
        CHECK (email_editor_mode IN ('VISUAL', 'HTML'));

GRANT INSERT (email_editor_mode) ON public.sequence_steps TO app_api;
GRANT UPDATE (email_editor_mode) ON public.sequence_steps TO app_api;

DO $postcondition$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_constraint
         WHERE conname = 'sequence_steps_email_editor_mode_check'
           AND conrelid = 'public.sequence_steps'::pg_catalog.regclass
    ) THEN
        RAISE EXCEPTION '0055 postcondition failed: sequence_steps_email_editor_mode_check is missing';
    END IF;
    IF NOT pg_catalog.has_column_privilege(
        'app_api', 'public.sequence_steps', 'email_editor_mode', 'UPDATE'
    ) THEN
        RAISE EXCEPTION '0055 postcondition failed: app_api cannot UPDATE email_editor_mode';
    END IF;
END;
$postcondition$;

COMMIT;
