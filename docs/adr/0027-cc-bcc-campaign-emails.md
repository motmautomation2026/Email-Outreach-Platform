# CC and BCC on campaign emails

## Status

Accepted by the product owner on 2026-12-23 (I-96), with the changes to D9 and D12 and the Gmail BCC switch in D5 that the owner asked for. Migration `0058_email_cc_bcc.sql` is prepared and **not applied**.

Every new column defaults to empty, and every digest, header and payload is unchanged when CC and BCC are empty, so existing campaigns send byte-identical messages (D14).

## Context

Owners want to copy a colleague, an account manager or a CRM logging address on outreach emails. A read-only investigation (2026-12-23) found:

1. **There is no inbox reply composer.** The inbox (`api/v1/inbox.py`, `inbox-page-client.tsx`) only lists, reads, archives and marks conversations; nothing sends a manual reply. Inbound messages already store their CC/BCC in `inbound_messages.participants`.
2. One envelope (`OutboundMessageEnvelope`) carries a single `to_address`. Gmail and SMTP build raw MIME with `build_rfc5322_message`; SMTP passes `to_addrs=[to_address]`; Graph sends JSON `toRecipients` and, for same-thread follow-ups (ADR-0021), PATCHes `createReply` drafts with `ccRecipients: []`, `bccRecipients: []`.
3. Rate limiting: `capacity_debits.quantity` and the Lua `scope.quantity` exist, but every send debits `quantity=1`, and the rolling window stores **one sorted-set member per reservation** (`ZADD … reservation_id`, `ZCARD`, `ZREM`, and the recovery rebuild in `controller.py`). A quantity above 1 is therefore under-counted today.
4. Bounces: `BounceService.record` matches the bounced **message** and, for a mailbox DSN (`trust_recipient=False`), suppresses the address *we sent that message to*. A DSN for a CC address would today mark the message bounced, suppress the **lead**, stop its enrollments and count toward the mailbox bounce rate.
5. Replies: `ReplyMatcher` only corroborates a reply whose sender equals the message's `frozen_destination`. A reply from a CC participant is unlinked and never stops a sequence.
6. Open tracking is one pixel per message; there is no click tracking (ADR-0025). Unsubscribe links and `List-Unsubscribe` are signed per message for the lead.
7. Lead erasure (`0033`) scrubs message snapshots inside SQL functions.

Provider behaviour checked (2026-12-23):

- **Gmail API** (`users.messages.send`): the official reference says the message is sent to the recipients in the raw message's `To`, `Cc` and `Bcc` headers; there is no separate envelope. That Gmail removes the `Bcc` header from delivered copies is stated only by third-party documentation (Chilkat), not by Google. Gmail's daily limit counts recipients (To + Cc + Bcc) per message ([Workspace sending limits](https://knowledge.workspace.google.com/admin/gmail/gmail-sending-limits-in-google-workspace)).
- **Microsoft Graph**: the [message resource](https://learn.microsoft.com/graph/api/resources/message) has `ccRecipients` and `bccRecipients` (the BCC list); [sendMail](https://learn.microsoft.com/graph/api/user-sendmail) takes them inside `message`, and [message update](https://learn.microsoft.com/graph/api/message-update) allows changing them only while the message is a draft (our `createReply` path PATCHes a draft). Exchange Online's recipient rate limit counts every To, Cc and Bcc recipient over a rolling 24 hours, and the per-message limit (default 500) counts the three together ([Exchange Online recipient rate limit](https://techcommunity.microsoft.com/blog/exchange/recipient-rate-limit-increase-to-10k-for-office-365-and-exchange-online/596935); [CodeTwo summary](https://www.codetwo.com/admins-blog/exchange-online-recipient-rate-limit/)).
- **SMTP**: recipients are the envelope `RCPT TO`; `smtplib.send_message` deletes `Bcc` headers before sending.

## Decision

### D1 Where CC/BCC is configured

- **Campaign level**: `campaigns.email_cc`, `campaigns.email_bcc` (`text[]`, default empty). Applies to every EMAIL step.
- **Per step**: `sequence_steps.email_cc_mode` = `INHERIT` (default) | `REPLACE` | `NONE`, with `sequence_steps.email_cc` / `email_bcc` used only by `REPLACE`. One mode covers both CC and BCC.
- Both campaign types (STANDARD and HYPER_PERSONALIZED). Campaign duplicate and step duplicate copy the configuration.

### D2 Allowed values, validated on save

Each entry is **either** a literal address **or exactly one** variable token (`{{field}}`, `{{custom.x}}`). No composition (`{{first_name}}@acme.com`) and no fallbacks: an address must never be assembled from lead data.

- Literal addresses are validated with the existing `normalize_email` (which refuses CR/LF and bad syntax) and stored as typed; comparisons use the canonical form.
- Variables are checked with the same unknown-variable rule as the body: unknown → 422.
- At most 5 CC and 5 BCC per configuration, enforced in the API and by `CHECK (cardinality(...) <= 5)`.
- An address cannot be both CC and BCC, nor repeated (422).
- The sender's own mailbox address is refused on save (422) when the campaign has that mailbox; it is also dropped at send (D4) because mailboxes can be added later.
- **Warning, not a block:** a literal CC/BCC equal to a lead in the campaign's audience returns a warning in the save response ("ana@acme.com is also a lead in this campaign"). It is still dropped at send (D4).

### D3 Resolution when the message is rendered

When a message is rendered (planning, or the paused-edit re-render), the step's effective configuration is resolved against the enrollment's **frozen variables** — the lead's own data only — and frozen on the message: `messages.cc_addresses`, `messages.bcc_addresses` (`text[]`, default empty). An empty or invalid resolved value is dropped and logged (`message.cc_dropped`, reason `empty`/`invalid`); it never fails the render. The message snapshot guard makes the lists immutable like the subject and body.

The message content digest includes the lists **only when either is non-empty** (`…\x00cc:a,b\x00bcc:c`), so every existing digest is unchanged and the send gate detects tampering with the recipients as it does with content.

### D4 Filtering at send (the authority)

In the send authorization transaction (where the lead's own suppression is checked), the frozen lists are filtered again; each drop is logged and recorded on the attempt with its reason:

| Dropped when the address | reason |
|---|---|
| is suppressed or unsubscribed in the workspace | `suppressed` |
| equals the To address | `is_recipient` |
| duplicates an earlier CC/BCC entry (canonical form) | `duplicate` |
| is the sending mailbox's address | `is_sender` |
| is the destination of **another** enrollment in the same campaign | `other_lead` |
| fails `validate_header_value` / `normalize_email` | `invalid` |

Dropping never fails the send. The same filters already run at render, so the frozen lists on the message are what is sent unless something changed in between (typically a new suppression); a send-time drop is logged with the message id, reason and count, and the capacity debit's `quantity` (D7) records how many recipients the attempt was sent to. Inbox display, reply corroboration and bounce attribution read the message's lists (a dropped address never received the email, so it can neither reply nor bounce). *Implementation note:* an earlier draft also stored the lists on `message_attempts`; that was dropped because it duplicated the message's lists and widened erasure for no extra evidence.

### D5 Providers

`OutboundMessageEnvelope` gains `cc_addresses` and `bcc_addresses` (default empty tuples). Each adapter runs `validate_header_value` over every address, like To.

- **Gmail**: `Cc` header; `Bcc` header in the raw message (the API's only way to address a BCC recipient). The `Bcc` header is never written by any other path.
- **SMTP**: `Cc` header; **no** `Bcc` header in the MIME; `to_addrs = [to] + cc + bcc`.
- **Graph**: `ccRecipients` / `bccRecipients` on the send and on the `createReply` PATCH (replacing the current empty lists).
- `build_rfc5322_message` writes `Cc` only when non-empty and `Bcc` only when the caller asks for it (Gmail), so an envelope without CC/BCC builds byte-identical MIME.

**Gmail BCC switch.** Google does not document that the `Bcc` header is removed from delivered copies (see Context). The owner checks it with a step test send that includes CC/BCC (D12), from a Gmail mailbox to their own addresses, and reads the To copy's raw headers. The setting `GMAIL_BCC_ALLOWED` (default `true`) is kept ready either way: when `false`, a campaign whose effective BCC is non-empty and which uses a Gmail mailbox fails preflight with "BCC isn't available for Gmail mailboxes: Gmail would show BCC addresses to the other recipients", the test dialog refuses BCC for a Gmail mailbox with the same message, and the send path drops BCC on Gmail (`provider_bcc_refused`) as a last line.

### D6 Same-thread follow-ups (ADR-0021)

- **CC (reply-all):** a threaded step with `INHERIT` takes the **parent message's sent CC list** (what the thread's participants saw), not a fresh resolution. `REPLACE` and `NONE` apply as configured — an explicit step choice wins.
- **BCC:** never inherited from the parent; a threaded step resolves its own effective BCC (`INHERIT` = the campaign BCC). The usual BCC is a CRM logging address that should receive every email, and BCC is not part of what the thread shows.

### D7 Limits count recipients

- The **MAILBOX** scope (and provider/account scopes) debits `quantity = 1 + len(cc) + len(bcc)` after D4 filtering, for **all three providers**. Gmail and Microsoft count recipients; for SMTP the host is usually one of those or a relay that also counts recipients, and RATE_LIMITING.md asks for conservative accounting. The mailbox default "50 per rolling 24 h" therefore means recipients.
- **CAMPAIGN and WORKSPACE** scopes keep debiting 1: the campaign daily limit is "emails per day", what owners set it as.
- The Redis rolling window is fixed to count quantity: a reservation adds `quantity` members (`reservation_id`, then `reservation_id:1…`), `release.lua` removes them all and the recovery rebuild re-adds `quantity` members per debit scope. With quantity 1 the members and every key are exactly as today.
- Planning (`campaigns/pacing.py`) divides a mailbox's cap by the campaign's **maximum** recipients per email (1 + the largest configured CC+BCC count across its EMAIL steps), so planned days match what the limiter will allow. The limiter remains the authority.
- UI: the campaign settings and review show "Each email counts as N recipients toward the mailbox limit" when N > 1 (N from the configuration; variables that resolve empty can only lower it).
- *Review follow-ups (2026-12-23):* a mailbox cap below N can never be met, so the limiter would defer those emails forever. Activation and resume preflight fail with `copies_exceed_mailbox_limit`, resume also re-runs the full CC/BCC check (copied mailbox, Gmail BCC switch), and saving a mailbox limit below N for a SCHEDULED, RUNNING or PAUSED campaign using that mailbox is refused (409, naming the campaigns) rather than pausing them. An email needing N free units at once can wait longer on a busy mailbox; the UI note says so (RATE_LIMITING.md).

### D8 Tracking

The open pixel cannot tell recipients apart: an open by a CC/BCC recipient counts as the lead's open. This is documented, and the campaign UI shows "Opens from CC/BCC recipients are counted as the lead's opens" when CC/BCC is set. There is no click tracking. The same applies to unsubscribe: a CC/BCC recipient who uses the link or the mail client's unsubscribe button **unsubscribes the lead** — the compliance-safe direction, documented and shown in the same note.

### D9 Bounces

`BounceService.record`, after matching the message: if the bounce names a failed recipient whose canonical address is in the matched attempt's CC/BCC lists and is not the destination, it is a **participant bounce**:

- no `message_bounce` row, no recipient outcome, no enrollment stop and no message cancellation for the lead; it does not count toward campaign bounce stats or the mailbox safety auto-hold rate;
- a HARD participant bounce suppresses **the CC address** (reason `HARD_BOUNCE`, evidence `{source, message_id, role: CC|BCC}`), which D4 then drops from later sends. This is safe for unauthenticated mailbox DSNs because the address is corroborated against what we actually sent; an address not on the message is never suppressed this way;
- a domain event `recipient.participant_bounced` records it.

If the message had CC/BCC and the bounce names **no** recipient, it cannot be attributed (owner decision): the **lead's sequence is stopped** (the enrollment stops with reason `BOUNCE_RECIPIENT_UNCLEAR`, so no further emails go to a thread that may be broken), but the lead's address is **not** suppressed, no recipient outcome is recorded, and it does **not** count toward the mailbox safety auto-hold or campaign bounce stats. The campaign leads sheet shows the lead as "Bounce, recipient unclear" for review. Behaviour for messages without CC/BCC is unchanged.

Implementation notes: neither a participant bounce nor an unattributed one writes a `message_events` BOUNCED row, which is what keeps them out of bounce stats and the auto-hold rate. A SOFT one of either kind is only logged. On a CC'd email, a mailbox DSN (untrusted) that names an address that is neither the lead nor a CC/BCC is treated as unattributed (stops the lead's sequence, suppresses nobody). A provider webhook (trusted) naming such an address keeps the existing rules. Follow-ups cancelled by an unattributed bounce get `terminal_reason = 'bounce_recipient_unclear'`; a domain event `message.bounce_recipient_unclear` records it. *Accepted risk (review 2026-12-23):* a lead sees the CC addresses and the email's Message-ID, so they could forge a mailbox DSN naming a CC address and get that address suppressed in the workspace. It cannot affect the lead, a BCC address (not visible to the lead) or any address not on the email, and cannot release a suppression; the CC addresses are the owner's own contacts. `EventRepository.ensure_recipient_address` now inserts with `ON CONFLICT DO NOTHING` (the worker role has no UPDATE on `recipient_addresses`, which `DO UPDATE` needed even without a conflict; that was a latent failure for webhook bounces naming a new address).

### D10 Replies

`ReplyMatcher` corroborates a sender that equals the destination **or** is in the matched attempt's CC/BCC lists, so a participant's reply threads into the lead's conversation. New campaign setting `campaigns.stop_on_participant_reply` (boolean, default **true**): a qualifying participant reply stops the lead's sequence like the lead's own reply; when false it is linked and shown but does not stop (the same mechanism that keeps auto-replies from stopping). Existing campaigns are unaffected: they have no participants.

Extended 2026-12-26 (I-109, approved by the owner): the setting also governs a reply from an address that was not copied but quotes our Message-ID (alias, colleague, forward). See [REPLY_SYNC](../architecture/REPLY_SYNC.md).

Changed 2026-12-26 (I-110): reply counts come from the confirmed links, so a participant's human reply counts as a reply of that lead even when the setting is off. The setting only decides whether the sequence stops.

### D11 Paused edits and the frozen sequence

CC/BCC is content. Step columns follow the existing guard (content columns may change on a PAUSED campaign's frozen steps; `email_cc_mode` is content, not structure). Campaign-level columns are editable in DRAFT and PAUSED only — enforced in the service and in `app_guard_campaign_snapshot`. Not-yet-sent messages are re-rendered by the existing post-resume reconcile, which also refreshes their CC/BCC. `compute_sequence_content_digest` and `compute_approval_digest` include CC/BCC only when set.

### D12 Test send and preview

- **Step test send** has an opt-in checkbox "Include CC/BCC in this test" (default off). Off: the test goes to the tester only. On: CC and BCC go **only to addresses typed in the test dialog** (same syntax and limits as D2, literal addresses only), never to the step's configuration or resolved lead variables, so a test can never email a real third party by accident. This is how the owner runs the Gmail BCC check (D5).
- The preview returns the resolved and filtered CC/BCC for the sample lead, with drop reasons; review/preflight lists the configuration and the recipient count (D7).

Implementation notes (API):
- Save warnings come back as `cc_warnings` on the campaign and step responses.
- Preflight re-runs the save check against the mailboxes assigned at that moment (`copies_invalid`), lists lead overlaps (`copies_lead_overlap`, a warning) and refuses Gmail BCC when the switch is off (`copies_gmail_bcc_refused`).
- The sequence response carries `max_recipients_per_email` for the "counts as N recipients" note.
- The preview is `POST .../steps/{id}/copies-preview`: unsaved editor values are allowed, and the response lists drop reasons. It applies the render-time filters only; suppression and other-lead checks happen at send.
- In the test dialog, a typed address a campaign send would drop (the test recipient, the sender, a duplicate, a suppressed address) is refused with a message, not silently dropped. The copies are part of the idempotency fingerprint.
- The leads sheet keeps the lead's status (it was sent) and sets `bounce_recipient_unclear` on the row, so the counts and filters do not change.
- Content digests include a step's CC/BCC only when it differs from the default (INHERIT with nothing of its own). Campaign-level CC/BCC is guarded by `app_guard_campaign_snapshot` instead.

### D13 Inbox

The conversation detail shows the CC of outbound messages (from the attempt) and of inbound messages (already stored). **The reply composer with CC/BCC is out of scope** (owner decision): there is no composer to extend (Context 1), and a manual-reply send path is a feature of its own. It is issue I-97 and will reuse D2, D4 and D5.

### D14 No change for existing campaigns

All new columns default empty / `INHERIT` / `true`; digests and MIME include CC/BCC only when non-empty; rate-limit members are unchanged at quantity 1. A regression test proves a message without CC/BCC produces byte-identical MIME, Graph payload, SMTP recipients and content digest.

### D15 Data, security, erasure

- Migration 0058: the columns above with CHECKs (cardinality ≤ 5, mode values); `app_api` INSERT/UPDATE column grants on `campaigns`/`sequence_steps` like 0048/0055; `app_worker_general` INSERT/UPDATE (render and the paused re-render) and `app_api` INSERT (test sends) on the `messages` columns, `app_erasure` UPDATE; snapshot guard updated; `app_guard_campaign_snapshot` updated (D11); RLS unchanged (new columns on existing tables already under workspace RLS).
- Lead and campaign erasure clear `messages.cc_addresses/bcc_addresses` (`app_erase_recipient_records`); purge deletes the messages, because a resolved variable may hold the lead's personal data (the 0033 functions are updated in 0058).
- Addresses are never logged in full; logs carry the message id, the reason and a count.

## Alternatives considered

- **Resolve only at send**: the send gate could not detect a changed recipient list, and the preview could not show what will be sent. Rendering freezes it; send only removes.
- **Send BCC as a separate copy**: doubles sends and threads, and Gmail/Graph would show two sent items. Rejected.
- **Count recipients only for Gmail and Graph**: under-counts the many SMTP hosts that are Google/Microsoft or count recipients. Conservative accounting is the documented default.
- **Count recipients in the campaign limit too**: changes what an owner's "emails per day" means.
- **Allow composed addresses** (`{{first_name}}@{{domain}}`): lets lead data construct arbitrary recipients. Rejected.

## Consequences

- Mailboxes using CC/BCC send fewer emails per day (shown in the UI).
- Opens and unsubscribes by participants count for the lead (D8).
- The Lua rolling-window change touches every send; it is a no-op at quantity 1 and is covered by limiter tests.
- Apply 0058 before deploying the code; code without the migration fails on unknown columns.

## Owner decisions (2026-12-23)

1. The inbox reply composer is I-97; I-96 shows CC in the conversation view (D13).
2. SMTP mailboxes count recipients too (D7).
3. Same-thread follow-ups keep the earlier email's CC; BCC is resolved per step (D6).
4. `stop_on_participant_reply` defaults to true (D10).
5. Changed: an unattributable bounce on a CC'd message stops the lead's sequence without suppressing the lead or counting toward the auto-hold, and is shown for review (D9).
6. Added: the test-send opt-in with typed addresses only (D12).
7. Added: the `GMAIL_BCC_ALLOWED` switch (D5).
8. Agreed: no composed addresses (D2), campaign/workspace limits count emails (D7), a participant's unsubscribe unsubscribes the lead with a UI note (D8), erasure clears stored CC/BCC (D15).
