# CONTEXT.md — Project Briefing for Claude

Orientation for an AI coding agent working in this repository. Read this first, then
follow the pointers. It is a map, not a spec: the documents under `docs/` are the
source of truth, and this file deliberately links to them instead of copying them.

Snapshot date: **2026-10-20** (last commit `eecae3a`). Anything under "Current state"
can go stale; verify it against `git log`, `supabase/migrations/`, and the user before
relying on it.

Reading order for any task: `AGENTS.md` (authoritative engineering rules) →
`CLAUDE.md` (how Claude operates here) → this file → the docs for the area you are
touching → the existing code and tests.

---

## 1. What this product is

**Outly** — a multi-tenant SaaS for cold / outbound email outreach (references:
Instantly, Saleshandy, Lemlist; not a clone). Customers connect their own sending
mailboxes (Gmail, Microsoft 365, or custom SMTP/IMAP), import leads, build email
sequences, run campaigns, receive and manage replies, and watch deliverability and
analytics. Production runs at `https://outly.b2botix.ai`.

Primary journey:

```text
sign up → create workspace → connect mailbox → import leads → create campaign
→ audience → sequence (Email → Wait → Email …) → senders → schedule → review
→ activate → scheduler plans + dispatches → workers send → events tracked
→ replies sync into the unified inbox → analytics / deliverability / activity feed
→ pause → edit while paused → resume
```

Two campaign types (immutable once created, [ADR-0011](docs/adr/0011-hyper-personalized-campaign-type.md)):

- **STANDARD** — fixed templates with `{{variables}}`.
- **HYPER_PERSONALIZED** — an LLM writes each lead's email just-in-time (~60 min before
  its due time) from a per-step objective + reference email, lead facts, and optional
  company-website research. Sample previews and a manager approval gate activation.
  Same engine, state machines and send path as STANDARD; only the way a message's
  content snapshot is produced differs. Flag-gated (`PERSONALIZATION_ENABLED`).

Product docs: `docs/product/` — `PROJECT_CONTEXT.md` (long master context, 4k lines,
read selectively), `MVP.md`, `PAGE_MAP.md`, `USER_FLOWS.md` (UF-01…UF-37),
`USER_ROLES.md` (**the approved permission matrix**).

---

## 2. Tech stack and runtime topology

| Layer | Technology |
|---|---|
| Backend API | Python 3.12, FastAPI, SQLAlchemy 2 (Core/text SQL, **no ORM schema creation**), psycopg 3, pydantic-settings, PyJWT |
| Workers | Celery + Redis broker, plus standalone polling entrypoints (`workers/`) |
| Database / Auth / Storage | **Supabase Cloud** PostgreSQL (session pooler), Supabase Auth (JWT), Supabase Storage (private buckets: `imports`, `email-attachments`) |
| Frontend | Next.js 15 (App Router) + React 19, TypeScript, Tailwind 3, TanStack Query, react-hook-form + zod, TipTap email editor, vitest + Testing Library, Playwright e2e (`frontend/e2e`, stateful mock API, not in CI) |
| Packaging | Docker Compose — a **single** `docker-compose.yml` (production stack; also works locally; never pass `-f`) |
| Prod proxy | Host Caddy on a shared VPS: `/api/v1/*` → backend, everything else → frontend; `/api/v1/webhooks/*` deliberately returns 403 |
| CI | `.github/workflows/ci.yml`: backend (SQLite unit tests), backend real-Postgres (`pgserver`), workers, frontend |

Compose services (10, fixed project name `outly`): `redis`, `backend` (API), `frontend`,
`scheduler`, `rate-controller`, `worker-general` (queues `maintenance,imports,campaigns`),
`worker-events` (`webhooks`), `worker-send` (`email.send`), `worker-sync`
(`mailbox.sync`), and `worker-personalization` (flag-gated, `personalization` queue,
holds the LLM key). PostgreSQL is **external** (`DATABASE_URL`). Redis is transient by
design (prod uses the compose container; local `.env` uses Upstash).

Worker entrypoints in `workers/`: `celery_app.py`, `tasks.py`, `campaigns.py`,
`events.py`, `imports.py`, `send_task.py`, `sync_task.py`, `personalization.py`,
`personalization_worker.py`, `scheduler.py`, `rate_controller.py`, `smoke.py`.

Prod ports (host-bound to 127.0.0.1): API 4130, web 4131. Local default 8000 / 3000.

Environment variables: the full list with comments is `.env.example`; production
requirements are in `docs/operations/DEPLOYMENT.md`. Groups: app/DB/Redis, Supabase
(URL, JWT secret/audience, service-role key — server only, storage buckets), Google and
Microsoft OAuth, `MAILBOX_ENCRYPTION_KEY[_ID]` (prod reuses the dev key — existing
mailbox credentials are encrypted with it), scheduler/outbox tuning, sequence progression,
reply sync, open tracking (`TRACKING_*`), unsubscribe (`UNSUBSCRIBE_*`), mailbox default
limits, webhook secrets, and `PERSONALIZATION_*` (model, key, timeouts, caps, lead time).

---

## 3. Repository map

```text
AGENTS.md  CLAUDE.md  README.md  CONTEXT.md   rules + onboarding
docker-compose.yml  .env.example               single stack; env template (never commit .env)
backend/
  app/
    main.py                  FastAPI app
    api/deps.py              get_db, get_verified_principal, get_workspace_context, get_platform_operator
    api/v1/*.py              thin routers (one per module) → api/v1/router.py
    core/                    config, auth (JWT), permissions, crypto, errors, logging, audit, preflight
    db/                      session, context (RLS/role scoping), health
    modules/<domain>/        business logic: service.py + repository.py (+ schemas.py)
    schemas/  services/      shared pydantic models; task_dispatch, redis_health
  tests/                     ~100 files; tests/support/ = real-Postgres harness; tests/integration/ = LIVE Supabase (never run)
workers/                     Celery app + tasks, scheduler, rate_controller, send/sync/personalization entrypoints, workers/tests/
frontend/
  app/auth, app/onboarding, app/app/**   routes (dashboard, campaigns/[campaign_id]/{overview,audience,sequence,senders,schedule,review,analytics,activity,personalization}, leads, inbox, mailboxes, team, notifications, settings; analytics + deliverability redirect to dashboard)
  app/app/app-shell.tsx      dark sidebar, workspace switcher, Ctrl/Cmd+K search
  app/fonts                  self-hosted Plus Jakarta Sans (no font fetched at build/run time)
  components/{ui,campaigns,email-editor,leads,mailboxes,workspace,brand}
  lib/*-api.ts               typed API clients; api-client.ts, permissions.ts (mirror of backend), workspace-context.tsx, supabase/*
  middleware.ts              Supabase session refresh
  e2e/                       Playwright tests against a stateful mock API (`npm run e2e`)
supabase/migrations/         0001…0047 — the ONLY schema source
scripts/check_migrations.py  static migration checker
docs/{product,architecture,database,security,operations,adr}
infrastructure/vps/          Caddyfile snippet
```

Backend domain modules under `backend/app/modules/`: `campaigns` (activation, audience,
supplemental audience, sequence, scheduling, pacing, progression, rendering, preflight,
review, pause/resume reconcile, retime, reopen, list filters/counts), `sending`
(send service, gates, retry policy, reconciliation, recovery), `scheduler`
(due discovery, claims, outbox, due-campaign start, lost planning-job re-dispatch),
`mailboxes` (+ `providers/` Gmail, Microsoft Graph, SMTP/IMAP), `rate_limit` (Redis Lua
token buckets), `events` (provider receipts, outbox, consumers, adapters), `replies`,
`inbox`, `tracking`, `unsubscribe`, `suppression`, `safety` (auto-holds), `leads`,
`imports`, `templates` (incl. HTML sanitizer), `personalization` (LLM port, prompts,
validators, research/egress, brand kit, JIT writer `jit.py`), `analytics` (incl.
campaign activity feed `activity.py`), `notifications`, `team`, `usage`, `admin`,
`bulk`, `erasure`.

---

## 4. Architecture in one page

Authoritative: [SYSTEM_ARCHITECTURE](docs/architecture/SYSTEM_ARCHITECTURE.md) (3.9k
lines — use its headings, don't read it whole) and the ADRs in `docs/adr/` (0001–0020).

1. **Modular monolith** ([ADR-0001](docs/adr/0001-modular-monolith.md)). One backend
   package; workers are separate entrypoints into the *same* code. Workers never
   reimplement campaign, suppression, permission or provider rules — they call the
   domain services.
2. **PostgreSQL is the source of truth for all durable state and work intent;
   Redis/Celery is transport only** ([ADR-0004](docs/adr/0004-postgresql-durable-redis-transient.md)).
   If Redis is flushed, work is rediscovered from the database. Mutation + domain
   event + outbox row commit in one transaction; a relay publishes the outbox to Celery.
3. **Durable message scheduling** ([ADR-0007](docs/adr/0007-durable-message-scheduling.md)).
   Future emails are `messages` rows with `due_at`, never day-long Celery ETAs. The
   scheduler claims due rows (`FOR UPDATE SKIP LOCKED`), sets `QUEUED` with a
   `dispatch_generation`, and writes an outbox item. It also starts due SCHEDULED
   campaigns, skips mailboxes that cannot send, and re-dispatches lost planning jobs
   (PENDING > 1 min or expired lease). See `SCHEDULER.md`, `QUEUES.md`, `WORKERS.md`.
4. **Message state machine** (`MESSAGE_STATE_MACHINE.md`):
   `PLANNED → SCHEDULED → QUEUED → SENDING → SENT | RETRY_SCHEDULED | UNKNOWN_OUTCOME | FAILED | SKIPPED | CANCELLED`.
   Only a newly authorized `SENDING` attempt may call a provider. The authorization
   transaction re-checks every gate (campaign RUNNING, enrollment ACTIVE, suppression,
   reply facts, mailbox health + credential generation, window, capacity, no safety hold,
   rate-control generation). **`UNKNOWN_OUTCOME` is never auto-resent** — it is
   reconciled. `SENT` means provider accepted, not delivered.
5. **Campaign state machine** (`CAMPAIGN_STATE_MACHINE.md`):
   `DRAFT, SCHEDULED, RUNNING, PAUSED, ERROR, COMPLETED, ARCHIVED`. Users issue
   commands (with expected version + idempotency key); they never set status.
   Activation freezes audience + sequence for RUNNING/SCHEDULED/COMPLETED/ARCHIVED.
   No reopening COMPLETED/ARCHIVED campaigns as a state.
6. **Pause / resume / edits while paused**
   ([ADR-0020](docs/adr/0020-pause-resume-paused-edits-and-late-enrollment.md),
   supersedes the freeze rule *for PAUSED only*). Pause and resume are idempotent and
   record `paused_at` / `paused_total_seconds`. Waits keep elapsing during a pause.
   `campaigns.schedule_generation` is the resume fence. On resume a reconcile pass
   (`campaigns.reconcile_resume_chunk`) re-times and re-renders unsent STANDARD
   messages, spreads overdue follow-ups per mailbox (`SpreadPlanner`), and re-times
   already-planned hyper follow-ups (`campaigns/retime.py`, shared rule in
   `follow_up_timing.py`). While paused you may edit settings, step wording, waits,
   add/remove/copy/reorder steps after the frontier, attachments (STANDARD only), and add
   leads (SUPPLEMENT audiences = late enrollment). Hyper campaigns: attachments stay
   frozen; the JIT writer discards a generation whose step version changed. Finished
   leads are reopened only with `ResumeIn.include_completed` (STANDARD only). Resume is
   blocked while a planning job is FAILED (`planning_failed`); retry endpoints exist.
   Enforcement is both service-level and DB triggers (`app_guard_*` functions).
7. **Follow-ups** are created by a level-triggered sweeper
   ([ADR-0009](docs/adr/0009-sequence-progression-sweeper.md), `SEQUENCE_PROGRESSION_ENABLED`),
   not inside the send transaction.
8. **Provider abstraction** ([ADR-0006](docs/adr/0006-provider-abstraction.md),
   `PROVIDER_ARCHITECTURE.md`): Gmail API, Microsoft Graph, SMTP/IMAP behind one port;
   OAuth tokens/passwords stored as authenticated-encryption envelopes
   (`MAILBOX_ENCRYPTION_KEY[_ID]`); SMTP/IMAP egress is SSRF-hardened. Microsoft default
   scopes include `User.Read` (needed for Graph `/me` in `get_identity()`).
9. **Rate limiting** (`RATE_LIMITING.md`): Redis Lua token buckets reserved before
   send, debited durably; rebuilt from PostgreSQL after Redis loss by the
   `rate-controller`, which publishes a `rate_control` row (status + generation). Sends
   defer with `rate_control_generation_mismatch` until it is READY. The controller
   retries bootstrap every tick until it succeeds. Per-mailbox default cap is fail-closed
   (no cap ⇒ no send), [ADR-0019](docs/adr/0019-stateless-unsubscribe-and-default-mailbox-limits.md).
10. **Events/replies/suppression** (`EVENT_SYSTEM.md`, `REPLY_SYNC.md`, `SUPPRESSION.md`):
    provider receipts deduplicated → normalized effects; replies and bounces stop
    sequences; suppression is permanent per (workspace, address, reason) and never
    removed by imports, list edits or deletions. Reply sync is polling (Gmail/Graph/IMAP);
    push notifications are not implemented. Message-level open tracking
    ([ADR-0014](docs/adr/0014-message-level-tracking-events.md)); signed stateless unsubscribe
    ([ADR-0019](docs/adr/0019-stateless-unsubscribe-and-default-mailbox-limits.md)).
    Activation requires only that the signed unsubscribe link can be built; the
    workspace postal address and footer message are **optional** (changed 2026-10-08).
11. **Archive / purge / erasure / hard delete**
    ([ADR-0015](docs/adr/0015-archive-purge-and-erasure.md)): archive is a state, not a
    deletion; destructive commands are `SECURITY DEFINER` SQL functions owned by
    `app_erasure`, ADMIN/OWNER only, typed-confirmation, suppressions never deleted.
12. **Read models.** Dashboard (`/app/dashboard`) holds analytics + deliverability with
    one shared date range. The campaign **Activity** tab is
    `GET /workspaces/{ws}/analytics/campaigns/{id}/activity` — a read-only UNION over
    messages / message_events / message_attempts / recipient_outcomes /
    inbound_outreach_links with a keyset cursor, `counts_by_type` on the first page, and
    a derived "Delivered" label (qualified open or confirmed non-bounce reply — providers
    never confirm delivery). Clicks are not tracked anywhere. `GET /campaigns` supports
    `type` and `sort` (`updated_desc`, `created_desc`, `name_asc`, keyset cursors per
    ordering); `GET /campaigns/counts` returns per-status counts.

Personalization/AI specifics: ADRs 0011–0013 (campaign type, LLM port + data handling,
website research + outbound fetch), 0016 (API-process AI drafting + company analysis),
0017 (branded HTML email + sanitizer profile), 0018 (email craft rules + sequence playbook).
LLM provider is OpenAI via raw `httpx` behind a port; model name comes from env;
field allow-list means email/phone/LinkedIn are never sent to the model. The email
editor supports inline images with size and alignment (sanitizer allows them).

---

## 5. Multi-tenancy, auth and database security (the part that is easy to break)

- **Tenant root = `workspaces`.** Every tenant table carries `workspace_id`; composite
  `(workspace_id, id)` foreign keys prevent cross-tenant references. An ID alone never
  grants access; cross-tenant access must fail and tests should prove it
  (`docs/database/DATABASE.md`, `docs/security/SECURITY_ARCHITECTURE.md`).
- **Auth:** Supabase Auth issues the JWT; the backend verifies it
  (`core/auth.py`) and then resolves **current membership from the database** — role
  claims in the token are never trusted. Flow: identity → active membership → capability
  → composite workspace/resource lookup → lifecycle guard. Auth is verified before a DB
  connection is taken where possible (pool protection).
- **Roles:** `VIEWER < MEMBER < MANAGER < ADMIN < OWNER`. The matrix lives in
  `docs/product/USER_ROLES.md`, in `backend/app/core/permissions.py`, in the SQL function
  `app_has_permission()` (migration 0001) and in `frontend/lib/permissions.ts` — all
  must stay in sync. Unknown capability ⇒ deny. Frontend visibility is UX, not authorization.
- **RLS is enforced and forced.** The API connects as a non-owner, non-BYPASSRLS role;
  `get_db` does `BEGIN → SET LOCAL ROLE app_api → set_config('app.user_id'/'app.workspace_id', …, true)`
  (`db/context.py`). Context is **transaction-local**, so after any `commit()` the role
  and context must be re-established (`enter_api_scope`, `enter_worker_scope`).
  The API never uses the service-role key for ordinary requests.
- **RLS performance rule:** wrap per-statement functions in policies as
  `(SELECT app_has_permission(...))` / `(SELECT app_current_workspace_id())`, otherwise
  Postgres evaluates them per row (this made Analytics take seconds; fixed by 0047).
- **Least-privilege DB roles** (`DATABASE.md`): `app_api`, `app_connection`,
  `app_worker_general`, `app_worker_send`, `app_worker_sync`, `app_scheduler`,
  `app_rate_controller`, plus `app_erasure` and `app_integrity_guard` (owner of the
  guard functions). They have **column-level** INSERT/UPDATE grants: a new column needs
  explicit grants, or the write fails with `InsufficientPrivilege` — this is the most
  common cause of "works on SQLite, fails on Postgres". Cross-tenant discovery
  (scheduler, platform suppression, rate aggregation) goes through narrow
  `SECURITY DEFINER` functions with fixed `search_path` and revoked `PUBLIC` execute.
  The scheduler role cannot read `sequence_steps`.
- **Function ownership matters.** SECURITY DEFINER functions and guards check
  `CURRENT_USER`; if they end up owned by `postgres` they misbehave (see §7). A migration
  that does `CREATE OR REPLACE` on a guard needs
  `GRANT app_integrity_guard TO CURRENT_USER WITH INHERIT TRUE, SET TRUE` around it on
  Supabase.
- **Secrets:** never log, return, commit or embed. API DTOs, task payloads, logs and
  errors carry no tokens/passwords/bodies. Browser holds only the Supabase anon key.
- **Platform operators** (`PLATFORM_OPERATOR_EMAILS`, `/admin`) are a separate authority
  from workspace roles.
- **Unit tests run on SQLite** (no RLS/roles/grants). Anything touching SQL, grants,
  RLS or worker SQL must also be verified on real Postgres — see §8.

---

## 6. Database and migrations

- Migrations live **only** in `supabase/migrations/` (`0001_initial.sql` …
  `0047_rls_permission_check_once_per_statement.sql`). No Alembic, no SQLAlchemy
  auto-create. `python scripts/check_migrations.py` is the static checker;
  `python -m app.core.preflight` (read-only) also probes the migration state of a database.
- **Creating SQL is not permission to apply it.** Prepare a migration, give the review
  from `CLAUDE.md` §7 (Migration / Purpose / Creates / Modifies / Deletes / Constraints /
  Indexes / RLS / Functions / Existing-data impact / Application impact / Risk / Rollback),
  and wait for explicit approval. The user applies migrations themselves (usually via
  the Supabase dashboard SQL editor, which shows only the last statement's result — give
  them one query at a time). Never edit a migration that may be applied; add a new one.
- **Deploy order matters:** apply the migration *before* deploying code that
  selects/writes its new columns, otherwise sends/requests fail with permission or
  missing-column errors. Apply in numeric order.
- Schema reference: `docs/database/DATABASE.md` (per-table contracts) and
  `docs/database/MIGRATION_REVIEW.md`. Domain concepts: `docs/architecture/DOMAIN_MODEL.md`.
- plpgsql gotchas: an unset GUC is NULL and `IF NOT NULL` skips a RAISE — wrap in
  `COALESCE`; `position(x IN y)` cannot be schema-qualified (use `strpos`).

Migration groups (for orientation, not a substitute for reading them):
0001–0005 foundation (identity, leads/templates, mailboxes/campaigns, messages/events/inbox,
platform) · 0006–0020 bootstrap, imports, scheduler, send authorization, recovery,
reply sync, inbox, analytics, team/admin · 0021–0023 lead profile fields, frozen-variable
cap · 0024–0025 step pre-header + attachments · 0026–0029 hyper-personalization ·
0030–0032 tracking/reply-sync grants · 0033–0036 archive/purge/erasure, workspace
delete, campaign+mailbox hard delete · 0037 deliverability read grants (safety_holds,
message_attempts) · 0038 go-live mailbox limits + hold release · 0039 erasure function
ownership repair · 0040 campaign pause metadata · 0041 guard function ownership repair ·
0042 paused step/attachment edits · 0043 supplemental audience · 0044 hyper paused
reference edits · 0045 scheduler read on planning jobs · 0046 hyper paused structure
edits · 0047 RLS permission check once per statement.

---

## 7. Current state (verify before relying on it)

Facts gathered from commits and project notes up to 2026-10-20. The git tree was clean
at that point; all features below are committed.

- **Production:** shared Hostinger VPS (~45 other projects) with Supabase Cloud. The
  production Supabase project **changed** in October 2026 (the old project ref is
  refused); the current ref is in the user's notes, not here. Code is deployed by the
  user copying/building on the server — never by Claude.
- **Sending is live.** Real sends ran on production before the 2026-10-16 outage and
  resumed on 2026-10-19. Do not assume `SENDING_WORKER_ENABLED=false` any more; ask.
  No staged end-to-end rehearsal with every provider has been documented (checklist in
  `docs/operations/DEPLOYMENT.md`).
- **Migrations applied to prod are not tracked in the repo.** Best knowledge:
  0001–0019 applied (but 0014's `safety_holds` grant was missing in the old project —
  see 0037); 0033 applied; 0040–0045 applied 2026-10-12. **Unconfirmed:** 0020–0032,
  0034–0039. **Prepared, not applied (as of last notes):** 0046, 0047. Ask the user, or
  run `python -m app.core.preflight` / read-only catalog queries only if they ask you to.
- **Incident 2026-10-16 → 2026-10-19 (no sends for 2.5 days):** the server rebooted,
  the rate controller started before Docker DNS resolved `redis`, bootstrap failed once
  and never retried, so `rate_control` stayed RECOVERING and every send deferred
  silently with `rate_control_generation_mismatch` (no audit row; messages stay QUEUED
  and are re-claimed every ~5 min). Fixed in `eecae3a` (bootstrap retries every tick,
  `workers/tests/test_rate_controller_runtime.py`).
- **Function-ownership drift on prod:** all `public.app_*` functions were found owned
  by `postgres` instead of `app_erasure` / `app_integrity_guard` /
  `app_foundation_reader`. Effect: lead delete failed with the misleading
  `erasure:in_use` ("list is being captured") error. 0039 (erasure owners) and 0041
  (frozen-sequence guards) repair it; 0042/0044 needed the `GRANT … WITH INHERIT` fix.
- **Feature flags default OFF:** `SENDING_WORKER_ENABLED`, `SEQUENCE_PROGRESSION_ENABLED`
  (turning it on makes running campaigns send step 2), `PERSONALIZATION_ENABLED`,
  `OPEN_TRACKING_ENABLED`, `PERSONALIZATION_WEBSITE_RESEARCH_ENABLED`. Prod values are
  unknown to the repo — ask.
- **Production with sending enabled refuses to start** without `UNSUBSCRIBE_BASE_URL`,
  `UNSUBSCRIBE_SIGNING_KEY` (never rotate — links in sent mail break) and a real
  `PLATFORM_OPERATOR_EMAILS`.
- **Known defects from the 2026-10-07/08 read-only audit (readiness ~49/100), not
  fixed unless noted — re-verify in code before fixing:**
  RESTRICTED workspace not checked by send gates/scheduler (kill switch inert);
  messages of a disconnected mailbox stay QUEUED and can fill
  `SCHEDULER_MAX_OUTSTANDING_CLAIMS`, starving all tenants (scheduler now skips
  mailboxes that cannot send — partly mitigated); reconciliation re-polls the same 50
  `UNKNOWN_OUTCOME` rows every tick with no backoff; non-timeout `httpx.TransportError`
  after a Gmail/Graph send treated as definitively rejected (possible duplicate email);
  Gmail 403 rate/quota classified as INSUFFICIENT_SCOPE → terminal FAILED; no send-time
  window gate for retries (resume burst fixed by ADR-0020 reconcile); `circuit_state`
  never set; metrics in-process only, no Sentry/alerts; usage quotas are display-only
  (`check_entitlement` has no caller); public open-pixel endpoint takes a DB connection
  before validating the token (pool-exhaustion risk); `authorization_deadline` 30 s vs
  slow provider calls; one `mailbox.sync` worker; inbound HTML shown with a denylist
  sanitizer and no CSP; operator check is JWT email match without `email_verified`; no
  retention/partitioning for audit/outbox/debits; scheduler `recover_expired_claim`
  doesn't bump `dispatch_generation`. Capacity: Supabase session pooler (~15 slots) and
  VPS→pooler RTT are the binding limits.
- **Other limitations:** SMTP mailboxes without IMAP never see replies/bounces (and are
  never auto-held); Graph mailboxes get the unsubscribe footer link but no header;
  complaints are not measured; no click tracking; no warm-up, SPF/DKIM/DMARC checks or
  email verification; no Gmail Pub/Sub / Graph subscriptions (polling only); provider
  webhook endpoints are intentionally blocked at the proxy; unsubscribe after an
  enrollment stopped is not attributed to the campaign in the Activity feed; the feed
  scales ~linearly (fine to ~500k events/campaign); OpenAI data-retention terms and
  robots.txt policy for website research are open owner decisions.
- **Baselines that already fail (not yours to "fix" casually):** repo-wide `ruff`
  (~555 errors) and `mypy app` (~52) — CI marks them `continue-on-error`;
  `tests/static test_reviewed_chain` fails (62 migration-checker errors);
  3 `workers/tests/test_personalization_worker` tests fail on SQLite;
  `tests/integration/*` need the live Supabase project.

### Troubleshooting quick map

| Symptom | Check first |
|---|---|
| Campaign RUNNING, nothing sends, messages QUEUED, Redis queue empty | `select * from rate_control` (status/generation); `rate_control_generation_mismatch` in worker-send logs |
| Mailbox never sends | Mailbox limit row missing (`mailbox_limits_missing`, needs 0038), safety hold, mailbox health/credential generation |
| Lead/campaign delete fails with "being captured" | Function owners: `pg_proc` + `pg_get_userbyid(proowner)` (0039/0041) |
| "must be owner of function" applying a migration | Wrap with `GRANT app_integrity_guard TO CURRENT_USER WITH INHERIT TRUE, SET TRUE` |
| 500 `permission denied for table X` as `app_api` | Missing grant/policy in prod (e.g. 0014 → 0037); check `pg_policies` / `information_schema.role_table_grants` |
| Analytics / Activity slow | 0047 not applied (per-row `app_has_permission`) |
| Resume refused with `planning_failed` | A FAILED planning job — use the retry endpoint |
| Microsoft mailbox connect 403 on `/me` | Token without `User.Read` — reconnect |

---

## 8. Build, run, test

Windows host; PowerShell primary, Git Bash available. Use `npm.cmd` in PowerShell.

```powershell
# Backend
cd backend; python -m pip install -e ".[dev]"
python -m uvicorn app.main:app --reload
python -m pytest --ignore=tests/integration      # NEVER run tests/integration (hits the live project)
python -m ruff check . ; python -m mypy app
python -m app.core.preflight                      # read-only readiness + migration-state check

# Workers (from repo root)
$env:PYTHONPATH=".;backend"
celery -A workers.celery_app:celery_app worker --loglevel=INFO --queues=maintenance
python -m workers.scheduler

# Frontend
cd frontend; npm.cmd install; npm.cmd run dev
npm.cmd run lint; npm.cmd run typecheck; npm.cmd run test; npm.cmd run build
npm.cmd run e2e                                   # Playwright; needs PLAYWRIGHT_CHROME_PATH or a browser download

# Stack / migrations check
docker compose config ; python scripts/check_migrations.py
```

Test running gotchas (hard-won):

- **Never run bare `pytest` in `backend/`.** `tests/integration/` loads the repo-root
  `.env` and creates real auth users in the live Supabase project (this happened once,
  2026-10-12, and probably left an orphan user). Always `--ignore=tests/integration`.
- With the local `.env`, run backend tests as
  `PERSONALIZATION_ENABLED=false PERSONALIZATION_OPENAI_API_KEY= PERSONALIZATION_MODEL= python -m pytest --ignore=tests/integration -n auto`
  (pytest-xdist; full suite ≈ 3 min on 12 cores, ≈ 14.5 min serially before the harness change below). Worker tests: from repo root with `PYTHONPATH=backend:.`.
- **Real-Postgres harness** (no Docker): `backend/tests/support/real_pg.py`
  (`throwaway_database()` gives a fresh database: fully migrated ones are clones of a
  template built once per process/xdist worker on that worker's own server; `up_to=N`
  ones get a dedicated server, since later migrations and some tests change cluster-wide
  roles. Servers run pgserver's binaries via `pg_ctl` directly, each on its own port and
  temp data dir) and
  `real_seed.py` (`seed_world`). Tests are `backend/tests/test_*real_db.py`
  (e.g. `cd backend && python -m pytest tests/test_personalization_real_db.py`, ~20 s). Use it
  to verify RLS, grants, triggers and worker SQL **before** asking the user to apply anything.
  Act as a role via `SET LOCAL ROLE app_api|app_worker_general|…` plus the `app.*` settings.
  Local pgserver runs as superuser, so ownership problems that exist on Supabase may not
  reproduce unless you set owners explicitly.
  If the C: drive is full pgserver dies with `DiskFull`; point `TMP`/`TEMP` at another drive.
  Stop leftover `postgres.exe` processes when done.
- Under full-suite CPU load a few frontend tests (leads page, `email-step-dialog`) time out
  but pass alone. `tsc` rewrites tracked `frontend/tsconfig.tsbuildinfo` (revert it); a stale
  `frontend/.next` breaks `tsc` (delete it).
- Long quoted heredocs and `/tmp` paths misbehave in this shell on Windows; write scripts
  with the Write tool into the scratchpad and run them.
- Never send real email, call real OpenAI, or touch the production-linked Supabase project
  during tests; use fakes (`fake_model.py`, fake providers, fakeredis).

---

## 9. Working agreements specific to this user

- **Never connect to the production VPS** — no SSH, scp, docker, or file reads there, even
  read-only. Diagnose from the repo and public HTTP GETs; for server actions, write exact
  commands for the user to run and let them paste back output. (The server is shared with
  ~45 other projects; mistakes can hurt unrelated services. Never `docker system prune`
  or `down` outside the `outly` project; `caddy validate` before any reload; never reboot.)
- **Never apply migrations** or execute any irreversible/external action unless explicitly told.
  State plainly the difference between *prepared*, *tested*, *applied*, *deployed* — e.g.
  "Migration created — not applied." Read-only diagnosis of the prod database via the
  Supabase tools only when the user asks for it.
- Keep changes narrow; report unrelated issues separately rather than fixing them.
- Don't hide failures, silence errors, delete failing tests, or fabricate "tests passed".
- Update the one authoritative doc when behavior changes; record architecture decisions as
  new ADRs in `docs/adr/` (after the decision is approved, not after the code is written).
- The user is the owner of product decisions. When a decision is genuinely absent and
  affects architecture, surface it as a question instead of embedding a default.
- Finish meaningful tasks with the completion report from `AGENTS.md` §32 (Implemented /
  Files changed / Database changes / Config changes / Tests run / Decisions / Limitations).

---

## 10. Where to look for…

| Question | Start here |
|---|---|
| What should this feature do? | `docs/product/MVP.md`, `PAGE_MAP.md`, `USER_FLOWS.md` |
| Who may do X? | `docs/product/USER_ROLES.md` → `core/permissions.py` |
| Table/column/grant/RLS contract | `docs/database/DATABASE.md`, then the migration |
| Why was it designed this way? | `docs/adr/` (read the ADR for that area) |
| How does a campaign activate/plan/send? | `CAMPAIGN_ENGINE.md`, `modules/campaigns/activation_service.py`, `modules/sending/service.py`, `modules/scheduler/` |
| Pause / resume / paused edits | ADR-0020, `modules/campaigns/` (reconcile, retime, reopen, supplement), `personalization/jit.py` |
| Why didn't a message send? | §7 troubleshooting, `MESSAGE_STATE_MACHINE.md`, `modules/sending/gates.py`, `sending/retry_policy.py`, `workers/rate_controller.py` |
| Replies / bounces / inbox | `REPLY_SYNC.md`, `modules/replies`, `modules/events`, `modules/inbox` |
| Activity feed / analytics | `modules/analytics/activity.py`, `PAGE_MAP.md` §39 |
| Queues and worker groups | `QUEUES.md`, `WORKERS.md`, `docker-compose.yml`, `workers/` |
| Deploying / env vars / runbooks | `docs/operations/DEPLOYMENT.md`, `.env.example` |
| Security model | `docs/security/SECURITY_ARCHITECTURE.md` |
| A frontend page or its API client | `frontend/app/app/<area>/`, `frontend/lib/<area>-api.ts` |
| AI drafting / personalization | `modules/personalization/`, ADRs 0011–0013, 0016–0018 |
| Google Sheets sync (service account, column mapping, write rules) | [ADR-0024](docs/adr/0024-campaign-google-sheets-sync.md), `modules/sheets_sync/`, migration 0053 |

If code and documentation disagree, say so and ask — do not silently pick one
(`AGENTS.md` §2, §27).
