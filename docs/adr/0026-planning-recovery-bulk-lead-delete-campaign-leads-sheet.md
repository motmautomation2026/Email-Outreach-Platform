# Planning that never sticks silently, bulk lead delete, and the campaign leads sheet

## Status

Accepted — 2026-12-22 (I-91, I-86, I-87, owner's requirements). Extends [ADR-0020](0020-pause-resume-paused-edits-and-late-enrollment.md) (planning jobs, supplements, resume re-render) and [ADR-0015](0015-archive-purge-and-erasure.md) (deleting a lead). Migration `0056_enrollment_variables_refresh.sql` is prepared and **not applied**.

## Context

Production campaign "21-12-26 Metatie Fasteners" could not be prepared. Its audience has 97 members, one EXCLUDED at capture ordinal 26, so 96 ACCEPTED with the last at ordinal 97. ENROLL was sized `total_count = 96` but recorded `processed_count = 97` (the highest ordinal it had read). `campaign_planning_jobs_progress_check` (`processed_count <= total_count`) rejected the update, the job went FAILED with "An unexpected error occurred during enrollment", and every retry would fail the same way. The UI had no Retry button, so users re-added the leads (I-85).

The same week the database pooler ran out of client slots (I-90); a planning chunk that hits a refused connection also ended FAILED for good.

Separately, users asked to delete many leads at once from the Leads page (I-86), and to see and correct every lead of one campaign in a grid before resuming it (I-87).

## Decision

### 1. One unit per progress pair (I-91)

`processed_count` and `total_count` of a planning job always count the same thing.

- **ENROLL** counts *accepted audience members handled*. `total_count` is the audience's accepted count (unchanged). `processed_count` is no longer the cursor value: after each chunk it is recomputed as the number of accepted members at or before the cursor ordinal (`count_accepted_members_through`). The cursor (`after_ordinal` in `cursor_data`) still drives the keyset, so resume after an interruption is unchanged. Recounting, rather than adding the chunk size, also repairs a job that was mid-run under the old code when this ships.
  Rejected: `total_count` = ordinal span. It would make "96 of 97" visible to users for an audience of 96 people, and the span is not known before the last chunk.
- **RENDER** counts *messages rendered*. It renders every PLANNED first email of the campaign, so after a failed run it can find more than the job was sized for (a supplement's RENDER renders the activation's stranded messages; that is what lets I-85 settlement work). When the running count passes the estimate, `total_count` is raised to it in the same statement. The estimate (accepted count) is right in the normal case.
- The audit of every other pair is in the I-91 report: CAPTURE (safe: list membership is frozen by the capture gate between the API's count and the worker's candidate list), CSV import (safe: rows and the cursor count the same non-blank rows), Google Sheets sync and personalization (no cross-column bound that the code can exceed).

### 2. Transient failures retry, permanent ones fail at once with a real reason

- A planning chunk (CAPTURE, ENROLL, RENDER, including supplements) that raises a transient database error (`is_transient_database_failure`: connect refused or timed out, pooler max clients, connection dropped, statement or lock timeout, serialization failure, deadlock) is retried by Celery with backoff 5 s, 15 s, 45 s: 3 retries. The job keeps its lease owner (the Celery task id is kept across retries), so the retry re-claims it. Only after the third retry is it marked FAILED, with the reason "Database busy, retried 3 times".
- Anything else fails at once. The stored `error_reason` is safe and specific: an `AppError` message as before; a constraint failure names the database rule ("A database rule (campaign_planning_jobs_progress_check) rejected this step"); other errors say which step failed plus a reference (the task id) that finds the traceback in the logs. Never SQL, values, addresses or secrets. The full traceback is still logged.
- Per-lead attribution ("Lead #26: invalid email") is not attempted: the chunk is written in bulk and a failing lead cannot be isolated without retrying row by row. Invalid leads are excluded at capture and never reach ENROLL.

### 3. Retry from the UI

A "Retry preparation" banner appears on every campaign tab while any ENROLL/RENDER job of the current activation, including a supplement's, is FAILED. It shows the stored reason and calls the existing `POST /campaigns/{id}/planning/retry`, which now also re-runs failed supplement jobs (one `retry_planning_job` task per failed scope). It needs `campaigns.execute`, is disabled while a request is running, and toasts the outcome. `GET /planning` returns `failed_jobs` so the banner sees supplement failures too.

### 4. Stuck-planning alert

Every 5 minutes the scheduler (read-only, as for lost-job recovery) lists planning jobs of non-archived campaigns that are FAILED (not abandoned by the user) or PENDING/PROCESSING untouched for 15 minutes with no live lease, within the last 24 hours, with no cap (a cap ordered oldest first starved newer failures; re-listing an alerted job only re-runs a no-op). A RENDER waiting on an unfinished ENROLL is not listed (the ENROLL is). For each it logs `CAMPAIGN_PLANNING_STUCK` and queues `campaigns.notify_planning_stuck`, which re-checks the job as `app_worker_general` and sends one in-app notification to every MANAGER/ADMIN/OWNER, keyed by a domain event on `(job id, job version)` so a repeat of the same state is a no-op (the I-80 pattern).

### 5. Bulk delete of leads (I-86)

- "Delete" a lead keeps its ADR-0015 meaning: `app_erase_lead` (unsent emails skipped, enrollments stopped, personal data redacted, an active suppression kept, refused while a send is in flight). Same permission: `workspace.manage`. No new deletion model.
- New `POST /leads/bulk-delete` takes either `ids` (at most 1,000) or the Leads page `filter` (search, status, list), the confirmation word, and `dry_run`. The filter is resolved on the server inside the caller's workspace; more than 1,000 matches is refused (narrow the filter). A dry run returns the count and how many are in RUNNING/PAUSED/SCHEDULED campaigns for the confirm dialog.
- A real run sends `expected_count`, the `matched` the user confirmed. The server resolves the ids once, and if it now counts a different number it refuses with 409 `count_changed` ("The number of matching leads changed, review again") and deletes nothing; the dialog counts again. Above 50 leads the confirmation is the count itself, checked on the server too; at 50 or fewer it is the word DELETE.
- Leads are erased in batches of 100, each batch its own transaction (role and context set again after each commit; `app_erase_lead` re-checks the caller per lead), so locks on enrollments and messages are held briefly. A failure mid-way keeps the batches already committed; a repeat reports them as `already_deleted`.
- Each lead runs in its own savepoint; the response is `deleted` plus `skipped` with counts per reason (`already_deleted`, `not_found`, `send_in_flight`, `in_use`). An id of another workspace is `not_found` and nothing of that workspace is touched. A repeat call deletes nothing and reports `already_deleted`.
- **Change to ADR-0015**: bulk delete no longer requires archiving first. The owner asked for the single-delete semantics; the typed confirmation and the count plus active-campaign warning replace the archive step. `/leads/bulk-erase` stays for compatibility.

### 6. Campaign leads sheet (I-87)

- `GET /campaigns/{id}/leads-sheet`: one query (no per-row queries) over the campaign's audience members of the current activation (the activation audience and its supplements; for a draft, its latest captured audience), joined to the lead, the enrollment, sent/last-activity aggregates and list sources; server-side search, status/source filter, whitelisted sort, offset pagination (at most 200 rows a page), plus the counts at the top. Status is derived, first match wins: Removed (stopped as REMOVED, or the lead was deleted), Excluded (+ reason), Unsubscribed (unsubscribe or complaint), Bounced, Replied, Sent, Will send.
- The removed view shows who and when from `audit_events` (`campaign.leads_removed`, `lead.erase`). Audit rows are readable only with `audit.read` (ADMIN/OWNER); for other roles "who" is blank and "when" is the enrollment's last change.
- **Inline edit** goes through `PATCH /campaigns/{id}/leads/{lead_id}`, which checks the campaign is DRAFT or PAUSED (RUNNING and everything else is refused with "Pause the campaign to edit leads") and that the lead belongs to the campaign, then calls the existing `LeadService.update_lead` (validation, phone rules, `contacts.manage`, the I-71 erased-lead lock, optimistic `expected_version`). **Email is read-only in the sheet**: the campaign's recipient address is bound at capture (`frozen_destination`, address id, suppression checks); sending a captured lead to a new address is a different recipient. Change it on the Leads page and add the lead to a new campaign.
- **Edits reach the emails.** Emails render from the enrollment's `frozen_variables`, a snapshot taken at capture. For STANDARD campaigns the snapshot is now refreshed from the current lead when unsent emails are rendered: in RENDER (first emails), in the post-resume reconcile (before the existing re-render, which only re-renders a message no provider was ever asked to send) and when a follow-up is planned. Only a lead whose `contact_revision` moved past the captured one is read again. Sent messages never change. A refresh larger than 16 KB is skipped and logged. This needs `UPDATE (frozen_variables)` on `campaign_enrollments` for `app_worker_general` (migration 0056). Personalized (HYPER) campaigns keep the captured snapshot (their wording is generated per lead; out of scope).
- **Remove from campaign** (`POST /campaigns/{id}/leads/remove`, `campaigns.execute`, activated campaigns only, refused while planning is unfinished): the API records `campaign.leads_removed` (actor, lead ids) and queues `campaigns.remove_leads`, which stops each ACTIVE enrollment as REMOVED, skips its PLANNED/SCHEDULED messages (`terminal_reason = removed_from_campaign`) and supersedes pending generations. The lead itself is kept. A send already QUEUED/SENDING is not recalled. Idempotent. "Delete lead" in the sheet uses I-86.

### 7. Sheet and audience simplified (I-93, after production feedback)

- **Views, not one long list.** `GET …/leads-sheet?view=current|removed|excluded|all` (default `current`). The sheet opens on **In campaign** (Will send, Sent, Replied, Bounced, Unsubscribed). **Removed & deleted** shows who and when and why (removed from the campaign, lead archived, lead deleted from Outly). **Not added** lists leads left out at the check, with the reason. A status filter, when given, wins over the view. Counts are always for the whole campaign, so the tabs show their totals.
- **Status is more truthful.** New **Deleted** status (lead erased, or stopped as ERASED), kept apart from **Removed**. A lead that passed the check but was archived or unsubscribed before enrollment (skipped at enroll, I-92) shows as Removed (archived) or Unsubscribed, never Will send. Each label is a plain word with a one-line tooltip. "Excluded" reads "Not added".
- **Default columns** are email, first and last name, company, status, source and added. Phone, the sequence step columns, last activity and custom fields are under Columns.
- **Actions.** "Remove from campaign" is the primary action (In campaign view only). "Delete permanently" lives in a "More" menu, red, with the warning "This erases the lead from Outly everywhere, including other campaigns and lists. It can't be undone." The typed count above 50 (I-86) is kept.
- **Empty states** say why the grid is empty: no leads yet, no one left to email (with a link to Removed & deleted), nothing removed, everyone added, or no match (with Clear filters). When at least as many leads were removed or deleted as are still in the campaign, a note above the grid says so, with "Show them".
- **Audience card shows live numbers** from the sheet counts: "X leads will be emailed · Y excluded · Z removed, deleted or unsubscribed" (plus "N already emailed" once sending started), covering added leads and changes after the capture. The capture's own accepted/excluded numbers stay on the capture record; while the counts load, the card falls back to them.
- **Campaigns list card (I-94)** shows **In campaign** (Will send + Sent + Replied + Bounced, the same sheet statuses the Audience card adds up), **Sent** (emails really sent, erased leads' included), and reply / open rate as a share of **leads emailed** (leads sent at least one email), so both rates share one denominator. The numbers come with `GET /campaigns` as `stats`, one aggregated query per page (the sheet's row CTE takes a list of campaigns); the card no longer calls the analytics endpoint per campaign. The campaign Analytics tab keeps its own definitions (reply rate over emails sent).
- **Upload CSV on a paused campaign** reuses the import wizard and mapping, saves the file as a new lead list, then runs the same steps as "Add leads" from a list (ADR-0020 supplement: check, enroll, prepare). The result shows imported / already existed / skipped rows (with a link to the import for the reasons) and added / not added with reasons. A draft keeps the existing import-into-audience flow.
- **Planning banner reason.** The stored reason is the most recently failed job's (`ORDER BY updated_at DESC`), not the oldest. After Retry the old reason is hidden ("Retrying… the previous error is cleared"); the banner returns when nothing failed or a different reason is reported. Known limit: if the same error recurs, the banner stays on "Retrying…" until the page is reloaded (there is no per-failure timestamp in the API).

### 8. Changed lead data reaches unsent emails, and empty variables are caught (I-118)

A campaign was launched with 152 leads without a first name; re-importing the names changed nothing and nine emails went out as "Dear ,".

- **Import updates existing leads**: a row that matches a lead fills its empty fields by default (`existing_leads`: `fill`, `overwrite` or `skip`, stored with the job). An empty cell never clears a value. Jobs confirmed before this change keep the "not changed" they were promised.
- **Refresh lead data** (`POST /campaigns/{id}/leads/refresh`, `campaigns.execute`; `campaigns.refresh_lead_data`), also queued after a lead edit or an import that updated leads: each ACTIVE enrollment of a SCHEDULED, RUNNING or PAUSED standard campaign takes the lead's current values, and its emails that are unclaimed and were never offered to a provider are rendered again. Send times, generation, campaign status, sent and claimed emails do not change. Erased leads are skipped; the enrollment is locked, so a concurrent erasure redacts last. One `campaign.lead_data_refreshed` audit event per run that changed something, plus `campaign.lead_data_refresh_requested` with the user for the button. Personalized campaigns keep the captured values, as in section 6.
- **Migration 0062** adds this as a second, equally narrow way into the re-render exemption of `app_guard_message_snapshot`. Without it the values are refreshed and the emails follow at the next resume.
- **Empty variables**: preflight, resume and the leads sheet count the leads for whom a variable used without a fallback is empty, among leads that still get an email using it. From 50% the launch or resume is refused (`empty_variables_unconfirmed`) until it is repeated with `confirm_empty_variables`. If it is accepted, the space before punctuation is closed ("Dear," never "Dear ,").
- **Preview** (and test emails) use the lead's current values, which is what the next email renders with.

## Alternatives considered

- **Clamp `processed_count` to `total_count`**: hides the next unit mismatch instead of fixing it.
- **Drop or relax `campaign_planning_jobs_progress_check`**: the check found a real bug; keeping it costs nothing.
- **A SECURITY DEFINER function for "remove from campaign"** (synchronous, like erasure): needs a new privileged function and owner role handling (the 0039/0041 ownership drift). A worker task follows the existing retry/abandon pattern and needs no migration; the cost is a few seconds before the grid shows the lead as Removed.
- **Re-capturing the audience after edits**: re-captures everyone, re-runs exclusions and breaks the enrolled-lead identity; refreshing variables is narrower.

## Consequences

- A STANDARD campaign's unsent emails use the lead's values as they are when the emails are rendered or the campaign is resumed, also for edits made on the Leads page. The "frozen at capture" rule now covers the recipient address and eligibility, not the merge values.
- Without migration 0056 the worker checks the grant, logs `ENROLLMENT_VARIABLES_REFRESH_SKIPPED reason=migration_0056_missing` and keeps the captured values; the deploy preflight reports it as a warning. Apply 0056 before deploying the worker so edits reach emails.
- A lost `campaigns.remove_leads` publish is not re-dispatched automatically; the audit row exists and clicking Remove again is safe.
