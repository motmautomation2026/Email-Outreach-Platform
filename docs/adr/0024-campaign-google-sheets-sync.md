# Sync campaign data to Google Sheets

## Status

**Accepted — 2026-12-19.** Decisions D1–D7 are the project owner's, final as of 2026-12-19. This ADR records them and the implementation choices made within them. Backend, worker and migration only; the frontend is a later task. Migration `0053_campaign_sheet_sync.sql` is prepared and **not applied**.

## Context

Teams track outreach in a shared Google Sheet next to their own columns (comments, follow-up dates, deal value, qualification). They want Outly to keep the outreach columns of that sheet up to date for a campaign without a person copying data, and without Outly ever touching the columns the team owns.

Outly has no Google Workspace integration beyond Gmail mailbox OAuth (per-mailbox user tokens, `mail` scopes only). Reusing those tokens is not possible: they belong to sending mailboxes, not to the person who owns the sheet, and have no Sheets scope.

## Decisions (owner, 2026-12-19)

### D1 — access: one service account

Outly uses one Google service account (the "robot"). A user shares their sheet with the robot's email as **Editor**. Credentials come from `GOOGLE_SHEETS_SERVICE_ACCOUNT_JSON`, the base64 of the JSON key. The key is never logged or returned; the API returns only `client_email`, so the UI can say "share with X". A missing or invalid value makes the feature report "not configured" (`configured: false`, `503 sheets_not_configured` on actions); startup never fails because of it.

### D2 — several campaigns per tab

Rows are keyed by **(lead email, campaign)**. If the tab has no campaign column, Outly appends the header `OUTLY CAMPAIGN` at the end of the header row and uses it. Rows of other campaigns and rows typed by hand are left alone.

### D3 — frequency

Every `SHEETS_SYNC_INTERVAL_SECONDS` (default 900) per config, plus a manual **sync now**. At most one sync runs per config at a time (a database lease).

### D4 — permission and lifecycle

`campaigns.draft` (MEMBER and up) creates, edits, stops and syncs now; `product.read` views the status. Sync can be set up or started while the campaign is RUNNING, PAUSED or COMPLETED (*amended 2026-12-19: COMPLETED added*). Only archiving stops it: the config is kept and shown as STOPPED. A restored campaign's sync stays STOPPED; the Overview card offers a one-click Resume, which re-validates the sheet and mapping (the same save call) before restarting.

### D5 — column mapping

Outly reads the tab's header row and auto-matches each header by normalized name (case, spaces, punctuation and parenthesized suffixes such as `(EST.)` ignored) against its field catalogue. Unmatched headers are returned as **unmapped** for the user to map or skip; they never fail the setup. **EMAIL is required.** The mapping is stored per config. A header change detected later (a mapped header missing) sets the status to **NEEDS_MAPPING**: the sync pauses, managers get one notification, and nothing is deleted.

### D6 — write rules

- A row appears when the lead's first email is SENT.
- Outly-owned cells are updated, but **an empty value never overwrites a non-empty cell** (owner-confirmed 2026-12-19).
- Team-owned columns are **never** written.
- STATUS only moves forward (Replied > Unsubscribed > Bounced > Opened > Sent). A cell holding a value outside that vocabulary (e.g. "Meeting booked") is never overwritten.
- Rows are found by email + campaign on **every** sync (users may sort or move rows).
- Rows are never deleted.
- Values are written with `valueInputOption=RAW`, so lead data such as `=HYPERLINK(...)` is stored as text, never evaluated as a formula.
- **Dates are real date values** (*amended 2026-12-21*): EMAIL SENT DATE and LAST ACTIVITY DATE are written as serial numbers with the number format `dd-mmm-yyyy` (17-Dec-2026), date only, in the campaign's timezone. Lead custom fields have no date type, so they stay text.
- **Sheet formatting is never changed** (*amended 2026-12-21*). Outly writes values only, plus the number format of the date cells above. New rows fill the first empty rows below the last EMAIL value, skipping any row that already holds a value in a column Outly writes. If the grid is full, rows (or the campaign column) are inserted after its end with `inheritFromBefore=true`. `values.append` is not used: with `INSERT_ROWS` it inserted new rows above the pre-formatted ones, and `appendDimension` added unformatted columns.
- Reads and writes are batched (`values.batchGet`, `values.batchUpdate`, `spreadsheets.batchUpdate`); 429 and 5xx responses are retried with backoff.

### D7 — errors

Sheet not shared or deleted, tab missing, mapped header missing, quota: the config goes to **ERROR** or **NEEDS_MAPPING** with a readable message and a code. Managers get one notification per incident, using the I-80 pattern (a `domain_events` row with a semantic key, then one `notifications` row per MANAGER/ADMIN/OWNER). Only transient errors are retried automatically, with capped backoff.

### Owner answers (2026-12-19, part 2)

- UI: a "Sync to Google Sheet" button in the campaign top bar (RUNNING/PAUSED/COMPLETED, MEMBER+) opens the setup dialog; a "Google Sheet" card on the campaign Overview shows status, last sync, rows and errors with Sync now / Edit mapping / Stop / Resume. VIEWERs see the card read-only.
- `GET .../sheet-sync/custom-fields` lists the custom-field keys of the campaign's enrolled leads (`product.read`) for the mapping dropdown.
- Only **human** replies count: STATUS "Replied", REPLIED and REPLY SUMMARY ignore OUT_OF_OFFICE, AUTOMATED and BOUNCE classifications.
- Status PAUSED stays in the schema, unused; the UI offers only Stop and Resume.

## Implementation choices (within the decisions)

1. **Module.** `backend/app/modules/sheets_sync/`: `google_client.py` (token and REST), `catalogue.py` (field catalogue, header normalization, auto-matcher, A1 helpers), `rows.py` (pure row builder), `differ.py` (pure: sheet cells + desired rows → cell updates + appends), `writer.py`, `repository.py`, `service.py`. API: `backend/app/api/v1/sheet_sync.py`. Task: `workers/sheets_sync.py`.
2. **Token.** `google-auth` (exact pin) builds and signs the service-account assertion and holds the token until it expires. Its HTTP transport is a small adapter over `httpx` (already a dependency), so neither `requests` nor the Google API client library is added. The Sheets REST calls use `httpx` directly. Scope: `https://www.googleapis.com/auth/spreadsheets` only.
3. **Campaign column value.** `"<campaign name> [<first 8 hex of the campaign id>]"`. A row belongs to the campaign when its campaign cell contains `[<short id>]`, so renaming the campaign does not orphan its rows. An existing header named `OUTLY CAMPAIGN` or `CAMPAIGN` (normalized) counts as the campaign column. If the column disappears after the config has written rows, the status becomes NEEDS_MAPPING (`campaign_column_missing`), not a silent re-append. A re-append would duplicate every row.
4. **Mapping storage.** `column_mapping` is `{header: value}`. The value is a catalogue field id, `custom:<key>`, `"team"` (team-owned) or `null` (skipped). Column positions are recomputed from the live header row on every sync, so moving columns is harmless. Only a missing mapped header is a header change.
5. **Empty values never overwrite** (confirmed by the owner). Outly does not write an empty value over a non-empty cell. For example, CLICKED is always empty because Outly has no click tracking, and a lead field cleared in Outly is left as it is in the sheet. This keeps D6 "update Outly-owned cells" from erasing what a person typed.
6. **Field sources** (verified against the schema, 2026-12-19). The row is one per enrollment whose earliest campaign message has `status = 'SENT'`:
   - email: `campaign_enrollments.frozen_destination` (the address actually emailed), else `leads.original_address`;
   - lead fields: `leads.*`, including `custom_fields`;
   - EMAIL SENT DATE: `messages.accepted_at` of that first SENT message (there is no `sent_at` column);
   - SUBJECT LINE: `messages.content_subject` of that message. This is the rendered subject the lead received, not the template with `{{variables}}`;
   - opened: a `message_events` OPENED row with `qualified_at` set (the analytics definition);
   - bounced: a `message_events` BOUNCED row or a `recipient_outcomes` HARD_BOUNCE;
   - unsubscribed: `recipient_outcomes` UNSUBSCRIBED;
   - replied and REPLY SUMMARY: the latest CONFIRMED `inbound_outreach_links` reply classified HUMAN_REPLY (or unclassified), with the first 300 characters of `inbound_messages.content_text`;
   - LAST ACTIVITY DATE: the latest of sent, qualified open, bounce, outcome and reply times.

   Erased leads (`leads.erased_at`) are not written. Dates use the campaign's current settings timezone (format: D6).
7. **Scheduling.** The scheduler loop discovers due configs once a minute and publishes `sheets_sync.run` tasks; the per-config cadence comes from `next_sync_at`. Discovery runs as `app_scheduler` through a read-only cross-tenant SELECT policy on five columns, the same pattern as 0011/0045, so no SECURITY DEFINER function is needed. **Sync now** sets `next_sync_at = now()` and publishes the task right away. If that publish is lost, the next discovery pass picks it up.
8. **Queue.** `sheets_sync.run` runs on the existing `maintenance` queue (consumer: `worker-general`, role `app_worker_general`). The work is low-volume and I/O-bound. `app_worker_general` already reads every source table and writes domain events and notifications. Running it on `campaigns` would let a slow Google call delay planning and progression, which feed sends. `mailbox.sync` has a single worker reserved for reply sync.
9. **Lease and fencing.** The task claims the config with an `UPDATE ... RETURNING` guarded on `lease_expires_at` (10-minute lease), then commits. It loads Outly data and commits again, so **no database connection is held during Google calls** (pool budget). Finalize is guarded on `lease_owner` and on the `version` read at claim time. Only API writes (save, stop) bump `version`, so a config the user changed or stopped during a run is never overwritten by that run's result: the run only releases its lease. The sheet writes are idempotent, so the next run converges. A claim is also refused while another config of the workspace holds a lease on the same tab, because both runs would choose the same empty rows; the refused config stays due and is offered again within a minute.
10. **Error classification.** 403 → ERROR `sheet_not_shared`. 404 → ERROR `sheet_not_found`. Tab not in the spreadsheet's metadata → ERROR `tab_missing`. A mapped header, EMAIL or the campaign column missing → NEEDS_MAPPING. 429, 5xx and network errors are first retried inside the client (up to 4 attempts, exponential backoff); if they still fail → ERROR `sheets_unavailable`, retried after `min(60 s × 2^failures, 1 h)`. Non-transient ERROR and NEEDS_MAPPING have no `next_sync_at`: they wait for the user to save the mapping again or press sync now. One notification goes out per incident: on entering ERROR/NEEDS_MAPPING, or when the error code changes. Notification type `campaign.sheet_sync_failed`, deduplicated by the semantic key `<config id>:<version>:<code>:<failure_count>`, only when the state transition happens.
11. **History.** `campaign_sheet_sync_runs` gets one row per finished run (started/finished, rows added/updated, error code). Retention is **90 days**: each finalize deletes that config's older runs.
12. **Deletion.** Both new tables cascade from `campaigns` (and the runs from their config), so campaign hard delete, purge and workspace delete (ADR-0015, 0034/0035) remove them without changes to those functions.

## Consequences

- Lead personal data leaves Outly into a customer-controlled Google Sheet. Lead erasure (ADR-0015) cannot reach rows already written there; the ADR-0015 erasure guidance must tell the operator to clean the sheet too. The sync stops writing an erased lead.
- The robot's single key is a platform secret. Anyone with it can edit every sheet shared with it. Rotate it in Google Cloud if it leaks; shared sheets keep working because the email is unchanged.
- Google quotas are per Cloud project (default 300 read and 300 write requests per minute, shared by all tenants). Each sync uses about 4 to 6 requests, so the default fits about 150 to 300 active configs per 15 minutes. Beyond that, raise the quota.
- A long sync takes one of `worker-general`'s two slots and can delay an import or a planning chunk by up to its duration.

## Alternatives considered

Per-user Google OAuth (a token per Outly user) would need a consent screen, token storage and refresh, and Google's verification of the Sheets scope. D1 chose the service account instead.
