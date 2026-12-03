# Restore (unarchive) archived campaigns

## Status

**Accepted — 2026-12-02.** The project owner chose this option ("Option B") on 2026-12-02. It **supersedes** the rule "no reopening ARCHIVED" in [CAMPAIGN_STATE_MACHINE](../architecture/CAMPAIGN_STATE_MACHINE.md) and decision 3 of [ADR-0015](0015-archive-purge-and-erasure.md) ("campaigns are duplicated, not restored"), for ARCHIVED campaigns only. COMPLETED campaigns still cannot be reopened directly. Migration `0052_campaign_unarchive.sql` is prepared and **not applied**.

## Context

Archiving is the only way to remove a campaign from the ordinary views, and it is also the step before a permanent delete ([ADR-0015](0015-archive-purge-and-erasure.md)). Until now it was one-way: an operator who archived the wrong campaign could only duplicate it, which loses the audience, the activation and its send history.

What archive does today (and what restore therefore has to undo):

- `campaigns.status = 'ARCHIVED'`, `archived_at` set, `previous_status` set to the state it came from (by the snapshot guard), `version` bumped, `campaign.archive` audit row.
- **Nothing else.** Messages stay as they were (unsent ones are not cancelled), enrollments, planning jobs, audiences and supplements, `campaign_mailboxes`, settings and the frozen sequence are untouched. Every send path requires `status = 'RUNNING'` (scheduler discovery and claim, send gate, progression, just-in-time personalization), so an archived campaign sends nothing.

So nothing beyond the campaign row needs undoing. What blocks a restore is in the database:

- `app_guard_campaign_snapshot` refuses every `ARCHIVED → other` change.
- The same guard copies the old status into `previous_status`, and `campaigns_previous_status_check` does not allow `'ARCHIVED'` there.
- The `campaigns_api_update` row policy only lets a `campaigns.draft` role (MEMBER) touch a row whose status is DRAFT, so a MEMBER could archive a draft but never bring it back.

## Decision

### R1 — command

`POST /workspaces/{ws}/campaigns/{id}/unarchive`, body `{expected_version}`. No `Idempotency-Key`: archive, pause and resume do not use one either, because status plus version already make them idempotent (ADR-0020). Permission is the same as archive: `campaigns.draft` restores a campaign that was never activated, `campaigns.execute` an activated one; a MEMBER asking to restore an activated campaign gets `403 forbidden`.

### R2 — target state

- Never activated (`activation_id IS NULL`) → **DRAFT**.
- Activated, whatever `previous_status` was → **PAUSED**. Never RUNNING or SCHEDULED. Nothing sends until a person clicks Resume, and Resume runs its normal revalidation (mailboxes, holds, planning, supplements) and the post-resume reconcile.

`previous_status` is not needed to choose the target; the rules above always decide.

### R3 — not restorable

A campaign whose data is gone cannot come back: `erased_at IS NOT NULL` (set by campaign erasure and by deleting a mailbox the archived campaign used) answers `409 campaign_not_restorable`. A purged campaign no longer exists, so it answers `404 not_found` like any unknown id.

### R4 — audit and idempotency

The transition writes one `campaign.unarchived` audit row with the actor, `before_state {"status": "ARCHIVED"}` and `after_state {"status": <target>}`. Repeating the command on a campaign that is already in its restore target (DRAFT for a never-activated one, PAUSED for an activated one) returns it unchanged, with no second audit row and no version bump; this is checked before the version, as for pause/resume. Any other non-archived state answers `409 state_conflict`, a stale version `409 conflict`.

### R5 — frontend

A "Restore" action on an archived campaign's overview page and in the Archived list's row menu, hidden for roles that may not restore it (VIEWER always; MEMBER for an activated campaign) and for campaigns whose data was removed. A confirmation dialog says "This campaign will come back as a Draft" or "This campaign will come back Paused. Nothing is sent until you click Resume." Success shows the toast "Campaign restored".

### Mechanism

- Service: `CampaignService.unarchive_campaign` / `CampaignRepository.unarchive_campaign`, next to archive, same pattern: permission peek, `SELECT … FOR UPDATE`, state and version checks, one guarded `UPDATE … WHERE status = 'ARCHIVED' AND version = :expected`, audit row, one transaction. Restoring to PAUSED also sets `paused_at` (kept if archive left one) so pause bookkeeping stays consistent.
- Migration 0052: the snapshot guard allows exactly `ARCHIVED → DRAFT` when never activated and `ARCHIVED → PAUSED` when activated, and leaves `previous_status` alone when leaving ARCHIVED; the update policy's USING lets a `campaigns.draft` role reach a never-activated ARCHIVED row (its WITH CHECK already allowed the result).

## Consequences

- A restored activated campaign keeps its activation, audience, sequence, enrollments, messages and history. On Resume the generation bump fences every message planned before the archive until the reconcile pass re-validates and re-times it, so a long archive does not release a burst.
- A campaign archived from COMPLETED comes back PAUSED; resuming it lets the completion check run again and it returns to COMPLETED when nothing is left to do.
- `previous_status` after a restore still holds the state before the archive; the audit trail records the restore itself.
- Bulk restore is not provided.
- **Deploy order:** apply 0052, then deploy the API and frontend. Until 0052 is applied, restoring fails with a database error and nothing changes.

## Alternatives considered

**Duplicate only (status quo)** — loses the audience and history. **Restore to `previous_status`** — could bring a campaign straight back to RUNNING/SCHEDULED and start sending without anyone choosing to; rejected by the owner. **Clear `previous_status` on restore** — the history CHECK is satisfied either way; keeping it avoids a column grant and an extra rule.
