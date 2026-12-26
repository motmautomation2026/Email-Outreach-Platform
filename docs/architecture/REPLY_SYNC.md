# Reply Synchronization

## Purpose and ownership

The backend conversations/mailbox services turn provider mailbox changes into normalized inbound messages, defensible outreach associations and recipient stopping effects. Worker-sync supplies runtime execution. This fulfills [MVP §§25–26](../product/MVP.md), [existing UF-25–UF-26](../product/USER_FLOWS.md) and [SYSTEM_ARCHITECTURE §§47, 56](SYSTEM_ARCHITECTURE.md). It does not implement a complete mail client, send automatic replies or infer campaign attribution from subject similarity.

## Provider sync contract

| Provider | Durable discovery model | Recovery and limitations |
|---|---|---|
| Gmail | Requires the `gmail.readonly` scope. Initial scan of `INBOX` limited to `REPLY_SYNC_INITIAL_HORIZON_DAYS` (default 30), then a `history.list` cursor filtered to `INBOX`. The mailbox position is captured *before* the scan starts and carried in a tagged cursor (`full`/`hist`), so a page token is never used against the wrong API. Polling only; no Pub/Sub watch is registered. | Invalid/out-of-range history cursor requires full resync. A message that cannot be read aborts the page (the cursor does not advance); only "no longer exists" is skipped. Own SENT/DRAFT copies are ignored. |
| Microsoft | Requires `Mail.ReadWrite` (also used to create the draft that reveals the Message-ID at send time). Inbox delta with an initial `receivedDateTime` horizon filter (falls back to plain delta if Graph rejects the filter); In-Reply-To/References are read per message because delta does not reliably return headers. Polling only. | Opaque continuation links are validated against the Graph origin. Match by RFC header when present, otherwise by `conversationId` + sender. |
| SMTP | Reply sync over **IMAP** for mailboxes saved with IMAP settings (993 implicit TLS / 143 STARTTLS, SSRF-pinned like SMTP). `INBOX` read-only, cursor `{uidvalidity, last_uid}`, initial horizon as above. The provider message id is the RFC Message-ID (fallback `imap:{uidvalidity}:{uid}`) so a UIDVALIDITY reset cannot store a message twice. | A mailbox without IMAP settings is parked (`IMAP_NOT_CONFIGURED`) and shown as such; SMTP alone never claims reply support. UIDVALIDITY change → resync. |

Gmail's history recovery and Graph's folder-specific delta model are documented in [Gmail sync](https://developers.google.com/workspace/gmail/api/guides/sync) and [Graph message delta](https://learn.microsoft.com/en-us/graph/delta-query-messages), checked 2026-09-09. Provider implementation must verify current scope, subscription renewal and identifier behavior before enabling it. These protocol facts do not freeze a commercial provider limit.

## How a mailbox becomes synchronized

Every scheduler tick first makes sure each CONNECTED mailbox has a `mailbox_sync_states` row (`ReplySyncService.ensure_sync_states`, idempotent), then dispatches due rows to `worker-sync`. Without that row nothing is ever dispatched, which is why replies were previously never detected. Before any provider call the sync checks that the stored connection can actually read mail (`mailboxes/reply_capability.py`: granted read scope for Gmail/Microsoft, IMAP settings for SMTP). A mailbox that cannot is parked as `UNAVAILABLE` with a reason (`RECONNECT_REQUIRED`, `IMAP_NOT_CONFIGURED`), mirrored to `mailboxes.sync_state`, and re-armed automatically when a new connection generation is created (reconnect, or changed IMAP settings). Failures back off exponentially (`REPLY_SYNC_MAX_BACKOFF_SECONDS`, `failure_count`) and are logged with mailbox, provider and retry time but never message content. A resync safety hold is released once the full resync completes.

## Checkpoints, scheduling and transactions

Persist mailbox/account generation, provider/folder scope, cursor, pending page continuation, lease owner/generation/expiry, last successful complete sync, next_due_at, failure count, sync status and optional subscription expiry. One owner per mailbox/folder; compare expected checkpoint version before commit. Periodic due discovery exists even when push notifications are enabled, so missed notification does not permanently lose replies.

Fetch one bounded page outside a database transaction. Validate source identity and normalize MIME/headers with size/depth limits. In a transaction under appropriate recipient/mailbox gates, upsert inbound records, record matching evidence, stop applicable enrollments, create/update conversations/events/outbox and advance the page checkpoint. Page cursor never advances before all its effects are durable. If bounded matching cannot finish in that transaction, persist unresolved inbox work and a mailbox pending-safety hold with the cursor; release hold only after durable processing completes.

End-of-scan checkpoint and `last_successful_sync_at` advance only after the entire incremental traversal finishes; one fetched page is not proof the mailbox is current. Database rollback causes page replay, protected by unique mailbox/provider-message identity. Process crash, Redis flush and scheduler restart resume from PostgreSQL. Lease generation prevents a late worker from overwriting a newer cursor. Never hold a transaction during provider paging.

Initial/full resync scans a documented relevant horizon, collecting headers/IDs before downloading unnecessary bodies. The horizon must cover active/retained outreach that can still receive replies; its exact duration is an Open Decision. A gap that cannot be covered is exposed as incomplete sync and holds follow-up sending. Reconnect to the same account increments generation, validates scopes and runs a catch-up/resync; reconnect to a different account must create a separate mailbox identity.

For IMAP, identity must include mailbox/folder identity, UIDVALIDITY and UID rather than a sequence number. UIDVALIDITY change invalidates the cursor and triggers deduplicated rescan. See the protocol's identifier semantics in [RFC 9051](https://www.rfc-editor.org/rfc/rfc9051.html), checked 2026-09-09. Supported move/duplicate semantics must be proven by adapter tests before claiming parity with API providers.

## Normalized message and association

Persist provider message/thread IDs scoped to mailbox, RFC Message-ID, In-Reply-To/References, normalized participants, subject, received/observed timestamps, direction, safe content or restricted content reference, automatic/DSN indicators, association status and evidence. Keep provider IDs distinct from RFC headers. Header claims are untrusted and bounded. A conversation can span several contexts; message links carry explicit campaign/enrollment attribution.

Outbound identifiers: every campaign send records `messages.rfc_message_id` — the Message-ID the recipient's reply will quote, as reported by the provider (Gmail is read back after sending, Graph returns it from the draft created before sending, SMTP uses the header we set) — and the provider thread/conversation id on `message_attempts.provider_thread_ref`. Message-IDs are compared without angle brackets and case-insensitively.

Matching order:

1. Verify mailbox/account/workspace and inbound direction; exclude own sent copies and obvious provider metadata notifications.
2. Match In-Reply-To/References against known outbound identifiers in that mailbox/workspace, then corroborate sender/participants and compatible thread context.
3. Provider thread/conversation identifiers may strengthen a unique candidate with corroborating participant/outbound context, but do not prove a campaign association alone.
4. If several campaigns/messages remain plausible or expected participants conflict, preserve UNRESOLVED with candidates/evidence restricted to the same workspace. No guessed campaign_id from subject or address alone.

**Replies from another address (I-109, 2026-12-26).** A reply whose In-Reply-To/References quote one of our Message-IDs is matched even when the sender is not an address that email went to (alias, colleague, forward): only someone who received the email can quote it. The link is recorded as `RFC_HEADER_OTHER_SENDER`, confidence MEDIUM, and is tried only when the sender-corroborated rules find nothing. It counts as a reply and stops an ACTIVE enrollment under the same `stop_on_participant_reply` setting as a CC/BCC participant. A shared provider thread without the Message-ID is still not enough from an unknown sender, several enrollments quoted at once stay UNRESOLVED, and an erased lead's email is never linked this way. The enrollment's state never affects matching: a reply to a COMPLETED, STOPPED or FAILED enrollment is linked and counted, and the enrollment is left as it is.

Matching may be retried when the original send result/identifiers arrive later: each complete sync run retries the mailbox's 50 newest UNRESOLVED messages. Upgrading an unresolved record to matched happens once under version check and applies previously unapplied stop/event effects atomically.

## Stopping, classification and conversations

A confidently recognized reply stops the matched ACTIVE enrollment, records reply fact/time and invalidates not-yet-authorized follow-ups in the same transaction. No analytics or AI classification must complete first. If enrollment already terminal, add outcome facts without reopening it. SENDING/UNKNOWN attempts retain evidence reconciliation and the bounded in-flight semantics of [MESSAGE_STATE_MACHINE](MESSAGE_STATE_MACHINE.md).

Approved policy (2026-09-26): only a recognized **human** reply stops the matched enrollment and counts as Replied. Out-of-office and other automatic responses, including mail-system notices that carry no parseable report (mailer-daemon style senders; "Warning: x@y - User unknown!" and "Expired: <our subject>" with no In-Reply-To, I-109), are stored, linked to the outbound email and shown, but neither stop the sequence nor count as Replied. Delivery-status notifications are recognized during sync (multipart/report, MAILER-DAEMON/postmaster senders, Exchange NDRs), parsed for the failed recipient, RFC 3463 status class and the original Message-ID, and routed to the shared bounce service (see [EVENT_SYSTEM](EVENT_SYSTEM.md)); they are never stored as replies. A DSN is attached to the original email by Message-ID, then the returned headers' references, and only if it carried no identifier at all by the recipient's most recent sent email (flagged as weaker evidence). Identifiers that match nothing are treated as contradicting evidence, and a DSN's claimed recipient can never suppress an address on its own. Suspicious/ambiguous evidence imposes a candidate-specific or mailbox hold for review rather than false attribution. Separate unsubscribe/complaint signals call suppression for workspace-wide prohibition. Reply alone stops the matched enrollment, not every campaign for that lead. Changing that product scope requires approval.

**CC/BCC participants ([ADR-0027](../adr/0027-cc-bcc-campaign-emails.md) D9/D10, 2026-12-23).** A reply from an address the email was CC'd or BCC'd to is matched to that email like the lead's own reply and threads into the same conversation. It stops the lead's sequence when the campaign's `stop_on_participant_reply` is on (default) and is stored without stopping it when off. A DSN on an email that had CC/BCC: naming the lead → the usual rules; naming a CC/BCC address → that address alone is suppressed on a hard bounce, the lead is untouched; naming nobody (or an unverified stranger) → the lead's sequence stops with `BOUNCE_RECIPIENT_UNCLEAR` ("Bounce, recipient unclear" in the leads sheet), nothing is suppressed and it does not count toward the bounce rate or auto-hold. The inbox shows CC on outbound and inbound messages; BCC is never shown.

**Unlinked replies in the inbox (2026-12-03).** An UNRESOLVED reply (since I-109 mostly Send-test replies and ambiguous ones) is listed in the Unified Inbox when it carries an outreach link, or when its In-Reply-To/References quote an email this mailbox sent (campaign or Send-test; the same bracket- and case-free Message-ID comparison as matching). It is tagged "Not linked to a lead" (no MATCHED reply in the conversation) and "Test" when it quotes a Send-test email, and the `UNLINKED` filter shows only those. Listing changes nothing else: unlinked replies never stop an enrollment or record an outcome. Sync keeps a reply that quotes a Send-test email even though test sends are never matching candidates. Mail quoting nothing we sent (including older unrelated mail stored before sync filtered) stays hidden.

Conversation identity uses mailbox/provider thread when reliable, otherwise a local conversation anchored to known outbound context or unresolved inbound ID. Unique keys prevent duplicate conversation creation. Matching a previously unresolved conversation must merge/link references transactionally without duplicating inbound records or deleting history. Inbox read/unread state is per user if enabled, not a provider cursor. MVP offers conversation review; compose/forward/AI classification remain unapproved extensions.

## Freshness and failures

Track sync freshness independently of connection health. Proposed safe default: multi-step campaigns require working reply-sync capability; follow-up authorization holds when sync is stale, incomplete or pending safety work exists. No system can guarantee detection of a reply that has not yet become observable upstream. The promise is immediate stopping once recognition commits, plus a reviewed freshness budget to reduce exposure.

| Failure | Behavior |
|---|---|
| Provider timeout/outage | Preserve cursor, backoff respecting API quota; mark LAGGING and hold follow-ups under policy. |
| Expired cursor / reconnect | RESYNC_REQUIRED; deduplicated catch-up before CURRENT. |
| Worker crash / duplicate task | Lease/checkpoint and inbound/effect unique keys prevent duplication. |
| Redis loss / task loss | Due sync records and pending receipt sweep rebuild tasks. |
| Database temporary failure | Do not advance cursor or acknowledge effects; replay page. |
| Deployment / concurrent cursor owner | Schema/generation guards; stale result cannot overwrite current checkpoint. |
| Reply before send-result commit | Preserve unresolved evidence and retry association when identifiers arrive. |
| Reply races with send/pause | Shared enrollment/safety gate serializes authorization; never change sent history. |
| Credentials rejected (I-80: revoked/expired refresh token, provider 401, IMAP login refused — error code `auth_failure`) | Not retried. The mailbox becomes RECONNECT_REQUIRED / DEGRADED with `connected_generation` NULL and `current_connection_generation` + 1 (the generation guard only lets a mailbox leave CONNECTED by moving forward, which also fences workers holding the revoked credential); guarded on the failing credential's generation so a concurrent reconnect wins. Sync is parked UNAVAILABLE. One `mailbox.reconnect_required` domain event per broken generation, and one in-app notification to each MANAGER/ADMIN/OWNER ("Mailbox X needs reconnecting. Replies can't be read."). A reconnect creates a new CONNECTED generation and the scheduler's discovery re-arms sync. A 403 (insufficient scope or quota) is **not** treated as revoked authorization. The campaign send worker and Send-test use the same helper (`mailboxes/reconnect.py`, I-81); whichever path fails first on a generation notifies ("… Sending from it is on hold." for send). |
| Connected without read permission | Parked UNAVAILABLE before any provider call (`reply_sync_status` RECONNECT_REQUIRED); the Mailboxes list, mailbox page and dashboard say "missing permission to read email" with a reconnect hint. |

## Security, observability and tests

Decrypt read credentials only in allowed sync runtime. Restrict raw inbound content; sanitize HTML and disable remote image loading in product previews. Validate opaque provider continuation URLs against known provider origin to prevent turning cursor fetches into SSRF. Do not log subjects, participants, bodies, cursor tokens or full provider payloads. Tenant-scoped queries prevent cross-account identifier collisions from crossing workspaces.

Measure oldest unsynced mailbox, checkpoint lag, invalid cursor count, unresolved matching age, duplicate observations, pending-safety holds and time from observed reply to committed stop. Alert on stale synchronization during active campaigns. User-facing mailbox state explains reconnect/resync/review action.

Tests must cover duplicate pages/webhooks, crash before/after checkpoint, lost notification, expired Gmail history, Graph folder traversal/moves, IMAP UIDVALIDITY reset, sent-copy exclusion, forged headers, shared subject across campaigns, aliases, ambiguous thread, reply before acceptance commit, late reply to completed campaign, cross-tenant ID collisions, HTML payloads and stale-sync follow-up holds. No live customer inbox is a test fixture.

## Open Decisions and definition of done

Approve exact reply recognition confidence rules, sync freshness SLO and the single-step send-only exception. (Decided 2026-09-26: OOO/automatic responses do not stop sequences; initial horizon defaults to 30 days; SMTP receive compatibility is provided by IMAP.) (Decided 2026-12-26, I-109: a reply from a different address is matched when it quotes our Message-ID.) Recommended fail-closed follow-up behavior may reduce sending availability; it avoids pretending reply stopping works on an unsynchronized mailbox. Related: [events](EVENT_SYSTEM.md), [suppression](SUPPRESSION.md), [providers](PROVIDER_ARCHITECTURE.md), [database](../database/DATABASE.md).
