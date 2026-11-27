# Platform transactional email via Resend (invitations first)

## Status

Accepted by the product owner on 2026-11-26. Decisions D1–D10 were chosen explicitly; the owner's answers to the draft's open questions are folded in as D10, D3 and Limits. Implementation is in the working tree (not committed or deployed). Two owner items stay open and do not block the code: the sending domain (Q1) and the Resend DPA review (Q4); see Rollout. This record does not execute any configuration or DNS change, and nothing has been sent.

**Settles the open item in [ADR-0008](0008-separate-transactional-email.md):** that ADR required a separate platform transactional provider but approved no vendor. This ADR picks Resend.

## Context

QA reported that invited teammates never receive an email (I-55). A read-only investigation (2026-11-26) found:

1. `PlatformTransactionalEmailTransport.send` (`backend/app/modules/notifications/transports.py`) is a stub. It delivers nothing, records the message only when `APP_ENV=test`, and logs only the category. No provider, settings, worker or queue for platform email exist.
2. `TeamService.create_invitation` (`backend/app/modules/team/service.py`) generates `secrets.token_urlsafe(32)`, stores only its SHA-256 `token_digest`, sets a 7-day expiry, and returns the one-time `invite_url` in `InvitationOut`. The raw token cannot be recovered later, so "resend" creates a new invitation (new id, new token) through the same function and revokes the old one.
3. The link host comes from `_invite_base_url` (`backend/app/api/v1/team.py`, I-56): the request `Origin` only if it exactly matches a configured CORS origin, else the first configured one.
4. Interim stop-gap: the OWNER copies the one-time link from the Team page and shares it themselves ([USER_FLOWS — Invitation Flow](../product/USER_FLOWS.md)).
5. The request transaction is opened by `get_db` (`BEGIN → SET LOCAL ROLE app_api → context`) and committed only when the dependency exits, after the handler returns. The stub is called today **inside** that transaction.
6. [ADR-0016](0016-api-process-ai-drafting-and-company-analysis.md) already has the pattern for an external call in a request: commit to release the pooled connection (`_release_connection` in `personalization/api_service.py`), then `enter_api_scope` (`backend/app/db/context.py`) before any later write.
7. `app_api` may already `INSERT` into `audit_events` (policy `audit_events_api_insert` and the column grant in migration 0005), provided the user/workspace context is set. `action` is free text (1–200 chars).
8. [PROJECT_CONTEXT](../product/PROJECT_CONTEXT.md) (around l.3299–3307) names Resend as suitable for the SaaS's own transactional mail, including workspace invitations, and not for cold outreach. Around l.3783 it names a separate `TransactionalEmailProvider`.

## Decision

### D1 Provider: Resend behind a port

- Add a `TransactionalEmailProvider` port in `modules/notifications/`, with one call: `send(message, idempotency_key) -> DeliveryResult`.
- **`resend` adapter:** calls `POST https://api.resend.com/emails` with the existing `httpx` dependency and `Authorization: Bearer <RESEND_API_KEY>`. No Resend SDK.
- **`none` adapter:** today's stub, kept for tests and development. It delivers nothing and reports `not_configured`.
- The rule from ADR-0008 stands: platform email never goes through customer mailboxes, and this provider is never used for outreach.

### D2 Timing: synchronous, after commit

Inside the create and resend requests, the order is:

1. Write the invitation and the `invitation.created` audit row (as today).
2. **Commit**, which also releases the pooled connection (the ADR-0016 `_release_connection` pattern).
3. Make the Resend call.
4. `enter_api_scope`, then write the D6 audit row in a new short transaction.

Rules:
- The HTTP call is never made inside a database transaction or while holding a pooled connection.
- Timeouts are about 3 s to connect and 10 s in total. One attempt, no retry.
- Header `Idempotency-Key: invitation:{invitation_id}`.
  - Resend supports this header. Keys are at most 256 characters and kept for 24 hours. A repeat with the same key and the same body returns the original response without sending again. The same key with a different body returns `409 invalid_idempotent_request`. Source: [Resend — Idempotency keys](https://resend.com/docs/dashboard/emails/idempotency-keys) and [Send email](https://resend.com/docs/api-reference/emails/send-email), read 2026-11-26.
  - With a single attempt per request, the key is a guard for future retries, not a current dedupe mechanism. A double-clicked "Create" makes two invitations with two ids, as today.

### D3 Fallback: delivery never fails the invitation

The response gains `email_delivery`: `"sent" | "failed" | "not_configured"`.

- `invite_url` is returned **only when `email_delivery != "sent"`**. When the email succeeded, the link is not shown (owner decision).
- When it is `failed` or `not_configured`, the Team page shows the existing one-time copy-link panel with wording that says why.
- A timeout or transport error is reported as `failed`, even though Resend may in fact have accepted the email (owner answer, Q3). Resend does not document which failures prove the email was not accepted. The UI says **"We couldn't confirm the email was sent. Share this link as a backup."** and shows the link. The email and the copied link carry the **same** token, so a duplicate is harmless.
- **Resend** keeps today's behaviour: a new invitation and token, which revokes the old ones, then another email under that new invitation's key.

### D4 Configuration

All new variables are optional, so existing deploys keep working:

| Variable | Default | Notes |
|---|---|---|
| `TRANSACTIONAL_EMAIL_PROVIDER` | `none` | `resend` or `none` |
| `RESEND_API_KEY` | (empty) | Secret. Never logged or returned; masked in settings repr. |
| `TRANSACTIONAL_EMAIL_FROM` | (empty) | e.g. `Outly <invites@notify.example.com>` |
| `TRANSACTIONAL_EMAIL_REPLY_TO` | (empty) | Optional |
| `INVITATIONS_DAILY_LIMIT_PER_WORKSPACE` | `20` | D10 |

If the provider is `resend` but the key or from address is missing, the app logs **one warning at startup** and behaves as `not_configured`. It does not refuse to start.

This deliberately differs from the existing `Settings` validators, which raise on production misconfiguration (for example wildcard CORS). An invitation without email still works through the D3 link, so a missing key is degraded behaviour, not unsafe behaviour.

### D5 Content

- **Subject:** `<inviter name or email> invited you to join <workspace> on Outly`.
  - Inviter name is `profiles.display_name` if set, else the inviter's verified email from the access token.
  - Workspace name is `workspaces.name`.
  - Line breaks are stripped and the length is bounded. Header injection is not possible through the JSON API, but a clean subject is still required.
- **Body:** HTML and plain text, both containing:
  - the workspace name
  - the role
  - "expires in 7 days"
  - an **Accept invitation** button linking to `{_invite_base_url}/auth/accept-invite?token=…`
  - the same URL as plain text, for clients that block buttons
- Every user-controlled value (workspace name, inviter name) is HTML-escaped in the HTML part.
- No tracking pixel, no images from third parties.
- **Open and click tracking must stay OFF** for the sending domain. Resend has both off by default per domain ([Resend — Tracking](https://resend.com/docs/dashboard/domains/tracking)).
  - Click tracking rewrites every link to the domain's tracking subdomain, which is served by Resend's click redirect. The invite token would then pass through, and be recorded by, that redirect.
  - Open tracking adds a pixel and is not useful here; Resend itself recommends disabling it for transactional email.

### D6 Audit

After the send, one row in `audit_events`:
- `invitation.email_sent`, or
- `invitation.email_failed` with `after_state = {"error_category": "<timeout|network|auth|rate_limited|rejected|server_error|not_configured>", "http_status": <int or null>}`.

Rules:
- The row has `target_type = 'workspace_invitation'`, `target_id = invitation_id`, and is written as the inviting user.
- It never contains the token, the URL, the recipient address, the subject or body, or the API key.
- `app_api` already holds the needed `INSERT` grant and policy (migration 0005). Today's sqlite fallback path in `create_invitation` writes `invitation.created` the same way, and in Postgres the `app_create_workspace_invitation` function writes it. **No migration.**
- `not_configured` is audited as `invitation.email_failed` with category `not_configured`, so an owner can see why no email went out.

### D7 Security

- The link host comes only from `_invite_base_url` (I-56).
- The raw token exists only in memory during the request, in the email body, and in the D3 response when delivery did not succeed.
- The token is never logged. That includes the uvicorn access log, which records the query string of `GET /invitations/verify?token=…`: `backend/app/core/logging.py` redacts `token` and `code` query parameters there (I-65).
- The recipient address appears only in the provider call. Logs carry the invitation id, the provider name, the outcome and the error category.
- Provider error bodies are not logged verbatim; they may echo the request.
- (The existing `invitation.created` audit row already stores `invited_email` as part of the invitation record. That is unchanged and outside D7, which covers logs and the new delivery rows.)

### D8 Deliverability

- Send from a domain or subdomain the owner controls (for example `notify.<product domain>`), verified in Resend with its SPF and DKIM records, plus a DMARC policy.
- Keep it separate from every customer outreach domain and mailbox, so the reputation of outreach and platform mail stays independent.

### D9 Scope

- Invitations only. The port is designed to be reused later for password reset and product notifications, each with its own ADR or amendment.
- No migration is expected: the delivery outcome lives in `audit_events` and the response, and nothing new is stored on `workspace_invitations`.

### D10 Per-workspace invitation cap (owner answer, Q2)

- At most `INVITATIONS_DAILY_LIMIT_PER_WORKSPACE` (default **20**) invitations per workspace in any rolling 24 hours. Create and resend both count, because each makes a new invitation row.
- The cap is checked first, before anything is written. Over the cap, the request is refused with **429 `invitation_daily_limit`**, and the Team page shows "Daily invite limit reached (20). Try again tomorrow."
- The count is a soft limit: two simultaneous requests at 19 can both pass. That is acceptable for an abuse cap; a lock would be needed for an exact one.
- This limits how much mail one OWNER can send under the platform's domain, and how much of the shared Resend quota one workspace can use.

## Consequences

- Invitees get an email, and the OWNER no longer has to share links by hand when delivery works.
- When delivery fails or is not configured, the existing copy-link panel covers it.
- A create or resend request can take up to about 10 s longer when Resend is slow. Its database connection is released for that time, but the API worker thread is not; this is the same trade-off as ADR-0016.
- The invitation flow now depends on a third-party US processor, and the Team page has three outcomes to render.
- The service must commit explicitly before sending. This is a second place in the API, after ADR-0016, where a handler ends its own transaction, and tests must cover the re-entered scope.
- No retry: a transient Resend failure falls back to the link instead of a second attempt.
- **Known defect found during implementation (not fixed here; needs a migration):** `app_create_workspace_invitation` (migration 0018) calls `pg_catalog.trim()`, which does not exist, so it fails on every Postgres. `create_invitation` then falls back to direct SQL. Because the rollback drops `SET LOCAL ROLE app_api`, that fallback runs as the connection's login role, outside RLS. This is pre-existing behaviour. The implementation keeps it, so invitations keep working; it narrows the `except` to database errors and re-enters the `app_api` scope after the commit, so the delivery audit row is written under RLS. A fix migration (use `btrim`, then remove the fallback) needs its own review and approval.

## Alternatives Considered

- **A background worker through the outbox** (`outbox_work`/`outbox_deliveries`, a Celery task). It gives retries and keeps the request fast, but the raw token is not stored, so the task would need it passed through a durable queue or would have to create the token itself. It also needs a new task, possibly a migration, and a way to report the outcome back to the Team page. Not now: one synchronous attempt with the D3 fallback is enough at current volume. Revisit when the port also carries password reset and notifications.
- **Supabase Auth invite** (`auth.admin.invite_user_by_email`). The built-in mailer is heavily rate-limited and meant for testing, so real use needs custom SMTP anyway. Templates live in the Supabase dashboard, not in the repo. The call creates an auth user before acceptance, and it produces a second token next to ours. Not chosen.
- **Amazon SES.** Cheaper at volume, but needs the AWS SigV4 signing (an SDK dependency or hand-written signing), sandbox exit approval, and bounce/complaint setup through SNS. More setup than the volume justifies today. The port keeps it open as a later adapter.

## Data handling

Sent to Resend per invitation:
- the invitee's email address
- the inviter's display name or email (subject)
- the workspace name and role
- the accept URL containing the raw token
- the from and reply-to addresses

Resend's terms, as stated on [Resend — Security](https://resend.com/security) and read 2026-11-26:
- Resend stores data in the **United States**; the region selected for a domain controls where mail is sent from, not where it is stored.
- Transfers rely on Standard Contractual Clauses and the EU-U.S. Data Privacy Framework.
- Email data is retained for 30 days on the Free, Pro and Scale plans. A token in a stored email is useless after 7 days or once accepted.
- A pre-signed DPA is available in the Resend dashboard (Settings → Documents), and the subprocessor list is at resend.com/legal/subprocessors.

**The owner should review Resend's current terms, DPA and acceptable-use policy before go-live**, and add Resend to the product's own subprocessor list and privacy notice.

## Limits

- **Launch plan: Resend Free (owner answer, Q5).** It allows **100 emails per day and 3,000 per month**, with 3 custom domains ([pricing](https://resend.com/pricing)). The API is limited to 10 requests per second per team on every plan ([rate limit](https://resend.com/docs/api-reference/rate-limit)).
- Hitting a quota or the rate limit returns `429` (`daily_quota_exceeded`, `monthly_quota_exceeded`, `rate_limit_exceeded`). That is reported as `email_delivery = "failed"` with category `rate_limited`, and the link is shown.
- The per-workspace cap (D10) is 20 per rolling 24 hours, so at least five workspaces' worth of invitations fit in the free plan's daily quota. More active workspaces than that can exhaust it, and the invitations then fall back to the link. Upgrade the Resend plan before that point.

## Rollout

**Open owner items (do not block the code):**
- **Q1, sending domain:** choose the domain or subdomain and from address (for example `Outly <invites@notify.YOURDOMAIN>`), and decide who adds its DNS records.
- **Q4, Resend DPA:** review Resend's terms, DPA and acceptable-use policy, and add Resend to the product's subprocessor list and privacy notice.

**Steps:**

1. **Resend account.** Add and verify the sending domain: SPF and DKIM DNS records as shown by Resend, plus a DMARC record. Confirm open and click tracking are off for it. Create a sending-only API key.
2. **Ship the code** with `TRANSACTIONAL_EMAIL_PROVIDER` unset (`none`). Behaviour is the same as the stop-gap, plus `email_delivery = "not_configured"`.
3. **Backend environment:** set `TRANSACTIONAL_EMAIL_PROVIDER=resend`, `RESEND_API_KEY`, `TRANSACTIONAL_EMAIL_FROM`, and optionally `TRANSACTIONAL_EMAIL_REPLY_TO`.
4. **Confirm the link host:** the first entry of `BACKEND_CORS_ORIGINS` must be the real app URL, because it is the link host whenever `Origin` doesn't match.
5. **Restart the backend** and check for the absence of the startup warning.
6. **Invite a mailbox the owner controls.** Check delivery, the SPF/DKIM/DMARC pass in the message headers, that the link is unmodified (no tracking redirect), and the `invitation.email_sent` audit row.
7. **Deploy order:** backend before frontend is safe, since the frontend can treat a missing `email_delivery` as the stop-gap. Frontend before backend is also safe if the frontend shows the link whenever `invite_url` is present.
8. **Rollback:** set `TRANSACTIONAL_EMAIL_PROVIDER=none`. No data to undo.

## Test plan

No test makes a real network call or sends real email.

- **Service and route** (fake provider injected through the port):
  - `sent` hides `invite_url`.
  - `failed` and `not_configured` return it.
  - The send happens after commit: the fake asserts the invitation row is visible from a separate session and that no transaction is open.
  - A provider exception never fails the request.
  - Resend calls the provider with the new invitation's idempotency key.
  - The D6 audit rows contain only the category and status.
- **Resend adapter** (`httpx.MockTransport`):
  - It sends the URL, the bearer header, the `Idempotency-Key` header and the JSON fields (`from`, `to`, `subject`, `html`, `text`, `reply_to`).
  - It maps 200 → sent; 401/403 → auth; 422/400 → rejected; 429 quota/rate → quota_exceeded/rate_limited; 5xx → server; timeouts and connection errors → timeout/network.
  - It never logs the key, the recipient, the token or the response body.
- **Content:** a workspace or inviter name with `<script>` and quotes is escaped in the HTML part; the subject has no line breaks; both parts contain the accept URL; there is no `<img>`.
- **Config:** `resend` without a key or from address logs one warning and yields `not_configured`; the default is `none`.
- **Real Postgres** (`backend/tests/support/real_pg.py`): the D6 audit insert succeeds as `app_api` after `enter_api_scope`, following the explicit commit.
- **Frontend:** the Team page shows "Invitation emailed to {email}" when the result is `sent` (no link), and the copy-link panel with the matching reason for `failed` and `not_configured`, for both create and resend.
