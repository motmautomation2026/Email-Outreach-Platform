# Deploying to the shared VPS (step by step)

This guide puts the platform on a VPS that **already runs other projects** and
already uses **Caddy** with a **wildcard domain**. Follow the parts in order.
Text in `UPPER_CASE` is a value you replace.

Files this guide uses:

| File | What it is |
|---|---|
| `docker-compose.yml` | Starts every part of the app (own project name, no clashes) |
| `infrastructure/vps/Caddyfile.snippet` | The block you add to your existing Caddyfile |
| `.env` (you create it on the VPS) | All settings and secrets |

## Ground rules for a shared server

- Only touch the new folder and the new Docker project. Do **not** stop, restart, prune
  or "clean up" anything else. Never run `docker system prune`, `docker compose down`
  outside this project's folder, or `docker rm -f $(docker ps -aq)`.
- Do **not** install nginx or certbot, and do not change the firewall. Caddy already does
  HTTPS.
- Do **not** reuse the existing folders `outreach`, `email_outreach`, `email_outreach_new`,
  `email_outreach_new_testing`. They may be running older versions. Use a new folder.
- Every container here belongs to the fixed Compose project `outly`,
  so it cannot collide with other projects' containers or networks.

## What you will end up with

```text
Browser ──HTTPS──> Caddy (already on the server)
                     ├── /api/v1/*  ──> backend  (FastAPI)
                     └── everything else ─> frontend (Next.js)

Containers (project "outly"):
  backend, frontend, redis, scheduler, rate-controller,
  worker-general, worker-events, worker-send, worker-sync

Outside the server: Supabase (database, login, file storage),
                    Google / Microsoft (mailbox connections)
```

The database is **not** on the server. It stays in Supabase.

---

## Part 1 — Push the deployment files (on your own computer)

```powershell
git status
git add docker-compose.yml infrastructure docs/operations/DEPLOYMENT.md
git commit -m "chore: add VPS production deployment files"
git push
```

Never add `.env`; it holds secrets and git ignores it.

---

## Part 2 — Look around the server first (read-only)

These commands only **read**. Log in and run them:

```bash
ssh root@YOUR_VPS_IP

free -h                                   # memory
nproc                                     # CPU cores
df -h /                                   # disk space
docker --version && docker compose version
docker ps --format 'table {{.Names}}\t{{.Ports}}'      # what is running and on which ports
ss -tlnp | grep LISTEN                    # every port in use on the host
docker ps | grep -i caddy                 # is Caddy a container?
systemctl status caddy --no-pager | head -5   # or a normal host service?
ls /etc/caddy 2>/dev/null                 # where the Caddyfile might be
```

Write down / keep the results. They decide two things:

1. **Free ports.** Pick two unused host ports for this app. The defaults are `8000` (API)
   and `3000` (website); if either is already listed by `ss` or `docker ps`, choose others,
   for example `4130` and `4131`.
2. **How Caddy runs.** On the host (`systemctl` shows `active`) or in a Docker container
   (`docker ps` lists it). Part 8 has one method for each.

**Result on this server (checked 2026-09-24):** 8 CPU cores, 31 GB RAM (about 13 GB available,
but the 2 GB swap is completely full, so do not add memory pressure), 195 GB free disk, Docker 29.7
and Compose v5.5. Caddy runs **on the host** as a systemd service (Part 8A applies; 8B does not).
Ports 3000, 8000 and about 45 others are taken by other projects, so this project uses
`4130` (API) and `4131` (website). Confirm they are still free right before starting:

```bash
ss -tln | grep -E ':(4130|4131)\b' || echo "4130 and 4131 are free"
```

If that prints any line, pick two other unused ports and use them everywhere below.

Memory: the stack uses roughly 1.5–2 GB when running, and building the website needs
about 2 GB extra for a few minutes. If `free -h` shows less than about 3 GB **available**,
tell whoever maintains the server before continuing; the other projects share that memory.

If the server says `System restart required`, do **not** reboot it on your own: that would
briefly stop every project on it. Schedule it with whoever owns those projects.

---

## Part 3 — DNS

Your wildcard record (`*.YOURDOMAIN`) already points to this server, so any new
subdomain works without a DNS change. The platform is called **Outly**, so use
`outly.YOURDOMAIN`. Check it is not already used in the existing Caddy files:

```bash
grep -rn "outly" /etc/caddy 2>/dev/null     # should print nothing
nslookup outly.YOURDOMAIN                   # should show this server's IP
```

Below, `YOUR_DOMAIN` means that full name, for example `outly.yourcompany.com`.

---

## Part 4 — Download the code (new folder)

```bash
cd ~
git clone https://github.com/naitik4129/Email-Outreach-Platform.git outly
cd outly
ls docker-compose.yml
apt install -y postgresql-client        # only if psql is missing; it is just a client program
```

If the repository is private, Git asks for a username and password. Use your GitHub username and a
**fine-grained Personal Access Token** (read-only "Contents" access) as the password.

All later commands run from `~/outly`.

---

## Part 5 — Prepare Supabase, Google and Microsoft (in your browser)

> **Which Supabase?** This server also runs a self-hosted Supabase (`supabase-kong`, `supabase-db`,
> `supabase-pooler`) for other projects. **Do not use it for Outly.** Migration `0001` creates
> database-wide roles (`app_api`, `app_scheduler`, ...) that would land in a database shared with those
> projects. Outly uses **Supabase Cloud**: project `gjfmwuwrlwfpbhlqysqh` (Seoul region,
> `aws-0-ap-northeast-2`), the same one your local `.env` points to. If you use that project for the
> live server, the test users and data created during development will be there too. If you
> want a clean production start instead, create a second Supabase Cloud project and run all
> of Part 5 against it.

### 5.1 Database tables (all files in `supabase/migrations/`)

Check whether your Supabase project already has them. If it is the project used in development,
it most likely does. Get the **Session pooler** string (port **5432**) from
Supabase → Project Settings → Database → Connection string. Do not use "Direct connection"
(IPv6 only) or the "Transaction pooler" (port 6543).

```bash
export DB="postgresql://postgres.PROJECT_REF:DB_PASSWORD@aws-0-REGION.pooler.supabase.com:5432/postgres"
psql "$DB" -c "select count(*) as app_roles from pg_roles where rolname like 'app\_%';"
```

- **Greater than 0** → the initial chain is already applied. Skip the loop below and never
  re-run applied migrations (permanent history, `AGENTS.md` sections 6–8). This check does **not**
  show that the project is up to date: compare the newest file in `supabase/migrations/` with what
  the project has actually applied, and review and apply only the missing newer files, one at a
  time, in order.
- **0** → empty project. Apply them in order. This changes your database, so do it deliberately;
  the loop stops at the first error:

  ```bash
  cd ~/outly
  for f in supabase/migrations/*.sql; do
    echo "=== Applying $f"
    psql "$DB" -v ON_ERROR_STOP=1 -f "$f" || { echo "FAILED at $f"; break; }
  done
  ```

  If a file fails, do not edit it. Keep the error text and ask for help.

**Hyper-personalized campaigns (migrations 0026–0029).** These are additive and are applied
like any other missing file: review each one (its header is the migration review), apply in order,
one at a time. **0026 must be applied before you deploy this version of the backend and workers**:
campaign creation and message planning select `campaigns.campaign_type`, so an unmigrated database
would fail for every campaign, standard ones included. 0027–0029 are needed only when you enable the
feature (Part 9, "Enable hyper-personalized campaigns"): 0027 before the worker, 0028 before the
scheduler sweep, 0029 before sample previews.

**Email tracking and reply sync (migrations 0030–0031).** Additive; review each header, apply in
order after 0026–0029. **Apply both before deploying this version of the backend/workers and before
enabling sending:** the send path records each email's Message-ID (needs the 0030 column grant) and
the reply pipeline needs the 0031 read grants; without them sends or reply processing fail with
`permission denied`. 0030 creates `message_events` (opens and bounces, one row per email and kind);
0031 lets the reply worker read `domain_events`/`outbox_work`. Neither changes existing rows.

**Open classification (migration 0032).** Additive; apply after 0030 and **before deploying** the
backend that classifies pixel hits (the code writes its new `message_events` columns). Only
human-like hits count as opens; scanner/prefetch hits are stored as evidence. It deliberately does
not backfill: opens recorded before it were never classified, so they stop counting in analytics.

**Go-live limits and hold release (migration 0038).** Additive and idempotent; review its header,
then apply it **before deploying** this version of the backend. It lets managers set a mailbox's
sending limit and release a safety hold, and it gives every existing mailbox a default limit of
50 emails per day, at least 60 seconds apart (new mailboxes get the same from the
`MAILBOX_DEFAULT_*` settings). Code deployed before it fails safe: a mailbox without a limit never
sends (messages are deferred with reason `mailbox_limits_missing`). No script here applies it;
apply it yourself like the others.

**Pause, resume, edits while paused and adding leads (migrations 0040-0046).** All seven are
additive (0041 is a repair, see below) and prepared only; review each header (it is the migration
review) and apply them one at a time, **in numeric order**: 0040 (pause bookkeeping columns), 0041
(owner of the two frozen-sequence guards), 0042 (edits to an activated campaign's emails while
paused), 0043 (leads added to a paused campaign), 0044 (reference-email edits for a paused
personalized campaign; needs 0042), 0045 (the scheduler may read planning jobs so it can
re-dispatch lost ones), 0046 (a paused personalized campaign is edited like a standard one:
waits, steps after the last reached one; needs 0044). Deploy the **worker** with 0046's code (the
post-resume task re-times planned personalized follow-ups and the personalization writer follows
edited waits); the post-resume task is the same one the resume already dispatches, so no new task
name or queue is involved. Apply them **before** deploying this version of the backend, workers and
scheduler. Deploy the **worker first** (new tasks), then the API, then the scheduler. Pause itself
keeps working on a database that has not had 0040 yet (it then skips the bookkeeping columns), so
the emergency stop never depends on a migration; every other piece of the feature needs its own.
Details: [ADR-0020](../adr/0020-pause-resume-paused-edits-and-late-enrollment.md).

**Follow-ups in the same thread (migration 0048).** Apply **after 0046 and 0047** and **before**
deploying the backend, workers and scheduler of this version: the send worker, progression and the
step editor read `messages.reply_to_message_id` and `sequence_steps.email_same_thread`, so this
code on a database without 0048 fails every send (the preflight reports `Migration 0048` as FAIL).
The migration alone changes nothing visible (the switch defaults off). It replaces
`app_guard_frozen_sequence_steps` like 0046 does, so the same `app_integrity_guard` elevation
applies. Details: [ADR-0021](../adr/0021-follow-up-same-thread.md).

**CC and BCC on campaign emails (migration 0058).** Apply **after 0057** and **before** deploying
the backend, workers and scheduler of this version: the step editor, render and send read the new
columns, so this code on a database without 0058 fails. It replaces `app_guard_message_snapshot`,
`app_guard_campaign_snapshot` and `app_erase_recipient_records`, so the same `app_integrity_guard`
elevation as 0046/0048 applies. Alone it changes nothing (everything defaults to empty). Deploy the
worker first, then the API and scheduler, then the frontend. **Gmail BCC check (owner, once):**
send a test from a Gmail mailbox with "Include CC/BCC in this test" ticked and a BCC address you
own; open the delivered copy in each inbox and view the original. If a `Bcc:` header is visible in
any delivered copy, set `GMAIL_BCC_ALLOWED=false` and restart the API and worker: BCC on Gmail
mailboxes is then refused by preflight (launch blocked) and the test dialog, and dropped at send
for a campaign already running. Details:
[ADR-0027](../adr/0027-cc-bcc-campaign-emails.md).

**Inbox sync status (migration 0060).** Lets `app_api` read six columns of `mailbox_sync_states`.
Independent of the other migrations and of the code. Until it is applied, `/inbox/sync-status`
answers 500 and the inbox shows no sync status; nothing else is affected.

**Member emails on the Team page (migration 0061).** Adds an `email` column to
`app_list_workspace_members()`, read from `auth.users`. Independent of the other migrations and of
the code; until it is applied the Email column stays empty. **Restart the backend after applying
it**: open connections may have prepared the old query and fail with `cached plan must not change
result type`.

**Refresh lead data (migration 0062, I-118).** Lets the planning worker rewrite the content of an
unsent, unclaimed email when the lead's values change. Needs 0058, and 0056 for the refresh to have
any effect. Alone it changes nothing. Apply it before the worker of this version; without it the
worker logs `LEAD_REFRESH_RENDER_SKIPPED reason=migration_0062_missing` and changed values reach
unsent emails at the next pause and resume. Deploy the worker before the backend (the backend queues
a new task), then the frontend.

To bring one campaign up to date by hand (dry run first; repeating `--apply` is safe):

```bash
run() { docker compose run --rm --no-deps -v "$PWD/backend/scripts/i118_refresh_lead_data.py:/tmp/i118.py:ro" worker-general python /tmp/i118.py "$@"; }
run <campaign_id>            # dry run, changes nothing
run <campaign_id> --apply
```

**Schedule changes reach planned emails (I-120).** No migration. Rebuild the worker, then the backend,
then the frontend. From then on every resume plans a standard campaign's waiting emails again. To do it
for one running campaign without pausing it (dry run first; repeating `--apply` is safe):

```bash
run() { docker compose run --rm --no-deps -v "$PWD/backend/scripts/i120_replan_campaign.py:/tmp/i120.py:ro" worker-general python /tmp/i120.py "$@"; }
run <campaign_id>            # prints the plan before and after, changes nothing
run <campaign_id> --apply
run --all-running            # every running campaign, one line each, changes nothing
run --all-running --apply    # one by one; failures are listed at the end (exit code 1)
```

`--all-running` covers all workspaces and skips personalized campaigns.

**Mailbox reconnect keeps its settings (I-124).** No migration. Rebuild the backend and the workers. SMTP
mailboxes whose login was rejected before this version have no credential row for their current
generation; list them and restore the rows (dry run first; repeating `--apply` is safe), then open each
restored mailbox and save its configuration. The script needs the new image:

```bash
run() { docker compose run --rm --no-deps -v "$PWD/backend/scripts/i124_mailbox_credential_repair.py:/tmp/i124.py:ro" worker-general python /tmp/i124.py "$@"; }
run            # lists every mailbox without a row and what rejected its login, changes nothing
run --apply
```

**Human-like sending gaps (I-121).** No migration. Rebuild the worker. Emails that are already planned keep
their even times until the campaign is paused and resumed, or planned again with the script above
([RATE_LIMITING](../architecture/RATE_LIMITING.md#mailbox-limits-and-pacing-go-live)).

**Mailbox limits per calendar day (migration 0063, I-122).** A mailbox's daily limit starts again at
midnight in the workspace's timezone. Here the order is **code first, then the migration**: the new
code works with both kinds of limit, but the previous worker-send cannot send against converted rows
(the database refuses its debit) and the previous backend would add a second limit row.

1. Rebuild the images and restart worker-send, worker-general, the other workers, the rate controller
   and the backend. Limits are still rolling at this point.
2. Check that no old worker-send or backend container is left (`docker compose ps`).
3. Review and apply 0063. It takes effect on the next email; nothing needs a restart, and Redis keeps
   its counts. Nobody has to change a limit: the mailbox limit may equal the campaign's.
4. Rebuild the frontend.
5. Emails that are already planned keep their times until the campaign is paused and resumed, or
   planned again with the I-120 script above. Do this after step 3.

`MAILBOX_24H_GUARD` in the worker-send log means a mailbox would have sent more than 120% of its limit
within 24 hours; the email was moved to a later time. To go back, run the rollback in the migration's
header **before** starting the old code. Do not re-run 0038 after 0063.

**Database whose `app_guard_*` functions are owned by `postgres` (production, 2026-10-09).** 0042
and 0044 assert that the two frozen-sequence guards are owned by `app_integrity_guard` and roll
back with `0042 postcondition failed: ... is not SECURITY DEFINER owned by app_integrity_guard`
when they are not. **0041_guard_function_ownership.sql** repairs exactly that (it is
idempotent and a no-op where the owners are already right). It first proves that `app_integrity_guard` has the privileges the guards need and stops
with nothing changed if it does not, then changes the owner of only those two functions. After it,
save one edit of a DRAFT campaign's email step in the app before continuing with 0042. Undo:
`ALTER FUNCTION public.app_guard_frozen_sequence_steps() OWNER TO postgres;` and the same for
`app_guard_frozen_step_attachments()`. The other `app_guard_*` functions keep working as
`postgres` and are left alone on purpose, so the preflight keeps listing them under `Function
ownership`.

**Is the database really up to date? The preflight now tells you.** The go-live preflight below
checks, with read-only catalog queries, which of migrations 0021-0048 the database has (`Migration
NNNN`), that there are no gaps in the chain (`Migration chain`) and that the `app_*` guard and
erasure functions have the right owner (`Function ownership`). A `FAIL` names the migration and what
breaks without it. If it reports `Function ownership` problems, the production database was set up
by something other than the committed chain: do not apply anything on a guess; look at it first
(read-only):

```sql
select p.proname, pg_get_userbyid(p.proowner) as owner, p.prosecdef as security_definer
from pg_proc p join pg_namespace n on n.oid = p.pronamespace
where n.nspname = 'public' and p.proname like 'app\_%'
order by 1;
```

Finish with `unset DB`.

### 5.2 Storage bucket

Supabase → **Storage → New bucket** named `imports`, **Public bucket off**. Skip if it exists.

Create a second bucket named `email-attachments` (also **Public bucket off**) for sequence-step attachments and inline images. Set `SUPABASE_ATTACHMENTS_BUCKET` if you name it differently. Migration 0025 does not create it.

### 5.3 Login redirect addresses

Supabase → **Authentication → URL Configuration**:

- **Site URL:** `https://YOUR_DOMAIN`
- **Redirect URLs:** add `https://YOUR_DOMAIN/**`

### 5.4 Collect your keys

Supabase → **Project Settings → API**: Project URL, anon public key, service_role key, and (if
shown) the JWT secret. If your project only has the newer signing keys, leave the JWT secret empty.
The service_role key goes only in the server `.env`.

### 5.5 Google (only if you connect Gmail)

Google Cloud Console → **Credentials** → your OAuth client → **Authorized redirect URIs**:

```text
https://YOUR_DOMAIN/api/v1/mailboxes/connect/gmail/callback
```

Enable the **Gmail API**. In "Testing" mode, add every person who will connect a Gmail account as a
**Test user**.

Reply detection needs the **`gmail.readonly`** scope (added to the consent screen's scopes). It is a
Google *restricted* scope: it works immediately for test users and your own Workspace, while a public
app needs Google's verification. **Gmail mailboxes connected before this version must be
disconnected and reconnected** to grant it; until then the mailbox page shows "Reply detection"
as needing reconnection and replies are not detected.

### 5.6 Microsoft (only if you connect Outlook)

Azure Portal → **App registrations** → your app → **Authentication** → **Web** redirect URI:

```text
https://YOUR_DOMAIN/api/v1/mailboxes/connect/microsoft/callback
```

Under **API permissions** the delegated permissions are now `Mail.Send` and **`Mail.ReadWrite`**
(plus `User.Read`, `offline_access`, `openid`, `profile`, `email`). Outlook mailboxes connected before this
version must be disconnected and reconnected to grant `Mail.ReadWrite`.

### 5.7 Resend — invitation emails (optional, [ADR-0022](../adr/0022-platform-transactional-email-resend.md))

Without this, invitations still work: the owner is shown a one-time link to share.
This mail is the platform's own, never customer outreach, so keep it on its own
(sub)domain, separate from every outreach mailbox.

1. Create a Resend account (the free plan allows 100 emails a day, 3,000 a month).
2. **Domains → Add domain**: use a subdomain you control, for example
   `notify.YOURDOMAIN`. Add the DNS records Resend shows (SPF `TXT`/`MX` and the
   DKIM records) at your DNS provider, then wait until Resend shows **Verified**.
3. Add a DMARC record for that domain if you don't have one, for example
   `_dmarc.notify.YOURDOMAIN  TXT  "v=DMARC1; p=none; rua=mailto:YOU@YOURDOMAIN"`
   (tighten `p=` later).
4. On the domain's settings in Resend, make sure **open tracking and click tracking
   are OFF** (they are off by default). Click tracking rewrites links, which would
   send the invitation token through a tracking redirect.
5. **API Keys → Create**: permission **Sending access**, limited to this domain.
   Copy it once; it goes into `.env` as `RESEND_API_KEY` (Part 6) and nowhere else.
6. Before go-live, the owner reviews Resend's terms and DPA (Settings → Documents)
   and adds Resend to the product's subprocessor list.

### 5.8 Google Sheets sync — service account (optional, [ADR-0024](../adr/0024-campaign-google-sheets-sync.md))

Without this, the campaign "Google Sheets" sync shows "not configured" and nothing else changes.
Requires migration `0053_campaign_sheet_sync.sql` (apply it before deploying the code).

1. In [Google Cloud Console](https://console.cloud.google.com/) pick (or create) a project for Outly.
2. **APIs & Services → Library → Google Sheets API → Enable.** No other API is needed (not Drive).
3. **IAM & Admin → Service accounts → Create service account**, e.g. name `outly-sheets`. Grant it
   **no** project roles (it only needs access to the sheets users share with it).
4. Open it → **Keys → Add key → Create new key → JSON**. The file downloads once.
5. Turn it into one line on your own computer: `base64 -w0 outly-sheets.json` (macOS:
   `base64 -i outly-sheets.json`; PowerShell:
   `[Convert]::ToBase64String([IO.File]::ReadAllBytes("outly-sheets.json"))`). Put the output in
   `.env` as `GOOGLE_SHEETS_SERVICE_ACCOUNT_JSON` (Part 6), then delete the downloaded file.
6. Users share their sheet with the service account's email (shown in the app, e.g.
   `outly-sheets@PROJECT.iam.gserviceaccount.com`) as **Editor**.
7. Quota: the Sheets API allows about 300 read and 300 write requests a minute per project, shared by
   every workspace. One sync uses about 4-6. If many campaigns sync, raise it under
   **APIs & Services → Sheets API → Quotas**. If the key leaks, delete it in **Keys** and create a new
   one; shared sheets keep working because the email does not change.

Both `backend` and `worker-general` (which runs the `sheets_sync.run` task on the `maintenance`
queue) read this value; the `scheduler` only needs `SHEETS_SYNC_INTERVAL_SECONDS`. Rebuild and
restart those three after changing `.env`.

---

## Part 6 — Create the `.env` file

### 6.1 Get the secrets

**`MAILBOX_ENCRYPTION_KEY`: reuse your existing one.** The Supabase project this app has been using
already holds mailboxes encrypted with the key in your local `.env` (a 64-character value).
Copy that exact value to the server. Do **not** generate a new one, or those mailboxes stop working.
Only if you connect to a brand-new, empty database should you create one with
`openssl rand -hex 32`.

**`PLATFORM_OPERATOR_KEY`: create a new one.**

```bash
openssl rand -hex 24     # → PLATFORM_OPERATOR_KEY
openssl rand -hex 32     # → UNSUBSCRIBE_SIGNING_KEY (keep it forever; see 6.2)
```

Copy values between your computer and the server through a password manager or `scp`, never
through chat or email.

> **`MAILBOX_ENCRYPTION_KEY`** encrypts every connected mailbox password/token. If empty, the app
> silently uses a public built-in key (`backend/app/core/crypto.py`), which is unsafe. If you change
> it later, connected mailboxes become unreadable. If you reuse a database that already has
> mailboxes, use the **same** key as before. Back it up somewhere safe.

### 6.2 Create the file

```bash
cd ~/outly
cp .env.example .env
nano .env
```

```env
APP_ENV=production
APP_NAME="Outly"

# Session pooler string, but starting with postgresql+psycopg://
DATABASE_URL="postgresql+psycopg://postgres.PROJECT_REF:DB_PASSWORD@aws-0-REGION.pooler.supabase.com:5432/postgres"

REDIS_URL="redis://redis:6379/0"
BACKEND_CORS_ORIGINS="https://YOUR_DOMAIN"
LOG_LEVEL=INFO
LOG_FORMAT=json

# Free host ports chosen in Part 2 (defaults 8000 and 3000)
BACKEND_HOST_PORT=4130
FRONTEND_HOST_PORT=4131

SUPABASE_URL="https://PROJECT_REF.supabase.co"
SUPABASE_JWT_SECRET="YOUR_JWT_SECRET_OR_EMPTY"
SUPABASE_JWT_AUDIENCE="authenticated"
SUPABASE_SERVICE_ROLE_KEY="YOUR_SERVICE_ROLE_KEY"
SUPABASE_STORAGE_BUCKET="imports"

# These three are baked into the website when it is built.
NEXT_PUBLIC_API_BASE_URL="https://YOUR_DOMAIN"
NEXT_PUBLIC_SUPABASE_URL="https://PROJECT_REF.supabase.co"
NEXT_PUBLIC_SUPABASE_ANON_KEY="YOUR_ANON_KEY"
# The new email editor (docs/adr/0029). Also baked in at build time. Off unless
# exactly "true"; see "Turn the new email editor on or off" in Part 9.
NEXT_PUBLIC_NEW_EMAIL_EDITOR="false"

FRONTEND_BASE_URL="https://YOUR_DOMAIN"

GOOGLE_CLIENT_ID="..."
GOOGLE_CLIENT_SECRET="..."
GOOGLE_REDIRECT_URI="https://YOUR_DOMAIN/api/v1/mailboxes/connect/gmail/callback"

MICROSOFT_CLIENT_ID="..."
MICROSOFT_CLIENT_SECRET="..."
MICROSOFT_REDIRECT_URI="https://YOUR_DOMAIN/api/v1/mailboxes/connect/microsoft/callback"
MICROSOFT_TENANT="common"

MAILBOX_ENCRYPTION_KEY="THE_64_CHARACTER_VALUE_FROM_6.1"
MAILBOX_ENCRYPTION_KEY_ID="v1"

# The built-in default is operator@example.com,admin@example.com; always override it.
# With SENDING_WORKER_ENABLED=true in production the backend refuses to start while it
# still holds a placeholder (example.com/org/net) address.
PLATFORM_OPERATOR_EMAILS="you@yourcompany.com"
PLATFORM_OPERATOR_KEY="THE_48_CHARACTER_VALUE_FROM_6.1"

SCHEDULER_ENABLED=true
SCHEDULER_POLL_SECONDS=5.0
SCHEDULER_BATCH_SIZE=50
SCHEDULER_CLAIM_LEASE_SECONDS=300
OUTBOX_PUBLISH_BATCH_SIZE=50
OUTBOX_LEASE_SECONDS=60
OUTBOX_MAX_ATTEMPTS=10

# Follow-up emails (step 2+ after a Wait). Keep false until you have read
# docs/adr/0009: turning it on makes already-running campaigns start sending
# their next step.
SEQUENCE_PROGRESSION_ENABLED=false
SEQUENCE_PROGRESSION_INTERVAL_SECONDS=30
SEQUENCE_PROGRESSION_CAMPAIGNS_PER_RUN=200
SEQUENCE_PROGRESSION_BATCH_SIZE=100
SUPABASE_ATTACHMENTS_BUCKET="email-attachments"

# Hyper-personalized campaigns. Keep false unless you follow Part 9's optional section.
PERSONALIZATION_ENABLED=false

# Keep false for the first start. Part 9 turns it on after checking.
SENDING_WORKER_ENABLED=false

# Reply detection (polling). How far back a mailbox's first scan looks, and the
# longest wait after repeated failures.
REPLY_SYNC_INITIAL_HORIZON_DAYS=30
REPLY_SYNC_MAX_BACKOFF_SECONDS=3600

# Automatic bounce hold: a mailbox whose 7-day bounce rate is above the limit
# (a fraction: 0.05 = 5%), once it has sent at least the minimum, stops sending
# until a manager releases it. ENABLED=false places no automatic bounce holds.
# Existing holds are never released by changing these. Soft bounces, mail loops and
# group restrictions on the recipient's side are not counted.
SAFETY_AUTO_HOLD_ENABLED=true
SAFETY_AUTO_HOLD_BOUNCE_RATE=0.05
SAFETY_AUTO_HOLD_MIN_SENT=40
# Owner decision 2026-12-07: production uses SAFETY_AUTO_HOLD_BOUNCE_RATE=0.30.

# Images for the email body decoded at once per API process (ADR-0028). Each can
# briefly use ~230 MB. Owner decision 2026-12-23: 1 (memory is tight).
IMAGE_DECODE_SLOTS=1

# Open tracking (optional; off by default). All three must be set for the pixel to
# be added. TRACKING_BASE_URL is the public address of THIS app (same origin as
# the site, e.g. https://outly.b2botix.ai) - the pixel is served from
# /api/v1/t/o/..., which Caddy already routes to the backend. Use a long random
# TRACKING_SIGNING_KEY (openssl rand -hex 32) and never change it casually:
# tokens in emails already sent stop working.
OPEN_TRACKING_ENABLED=false
TRACKING_BASE_URL=""
TRACKING_SIGNING_KEY=""
# A pixel fetch sooner than this after sending is a delivery-time scanner or
# prefetch, not a person, and is not counted as an open.
OPEN_TRACKING_MIN_DELAY_SECONDS=60

# Mandatory unsubscribe (docs/adr/0019). Every campaign email carries a signed one-click
# unsubscribe link and a List-Unsubscribe header. Campaign email is never sent without
# both values, a campaign cannot be activated without them, and with
# SENDING_WORKER_ENABLED=true the backend will not start. UNSUBSCRIBE_BASE_URL is the
# public address of THIS app (links are {address}/api/v1/unsubscribe/...). Generate the
# key with openssl rand -hex 32 and NEVER change it: links in emails already sent stop working.
UNSUBSCRIBE_BASE_URL="https://YOUR_DOMAIN"
UNSUBSCRIBE_SIGNING_KEY="THE_64_CHARACTER_VALUE_FROM_6.1"

# Sending limits for a newly connected mailbox (editable per mailbox in the app, 1-500 per day).
# Raise slowly: a new mailbox with no history is judged harshly by Gmail and Outlook.
MAILBOX_DEFAULT_DAILY_CAP=50
MAILBOX_DEFAULT_MIN_SPACING_SECONDS=60
# The scheduler claims no more messages than this are waiting for a send worker.
SCHEDULER_MAX_OUTSTANDING_CLAIMS=200

# Provider webhooks stay disabled (HTTP 503) until their secret is set. They are
# also blocked at Caddy; polling works without them.
EVENT_WEBHOOK_SECRET=""
GMAIL_WEBHOOK_SECRET=""
MICROSOFT_WEBHOOK_CLIENT_STATE=""

# Invitation emails (docs/adr/0022, Part 5.7). Optional: leave the provider at "none"
# and invitations show a one-time link instead. If "resend" is set but the key or the
# from address is missing, the backend logs one warning at startup and also falls
# back to the link. BACKEND_CORS_ORIGINS must list https://YOUR_DOMAIN FIRST: it is
# the host used in invitation links.
TRANSACTIONAL_EMAIL_PROVIDER=none
RESEND_API_KEY=""
TRANSACTIONAL_EMAIL_FROM="Outly <invites@notify.YOURDOMAIN>"
TRANSACTIONAL_EMAIL_REPLY_TO=""
# Invitations (create + resend) per workspace per rolling 24 hours.
INVITATIONS_DAILY_LIMIT_PER_WORKSPACE=20

# Google Sheets sync (docs/adr/0024, Part 5.8). Optional: empty = "not configured".
GOOGLE_SHEETS_SERVICE_ACCOUNT_JSON=""
SHEETS_SYNC_INTERVAL_SECONDS=900
```

Save with `Ctrl+O`, `Enter`, `Ctrl+X`, then:

```bash
chmod 600 .env
```

Leave the Google / Microsoft lines empty (`""`) if you do not use them. While
`SENDING_WORKER_ENABLED=false`, no real email can be sent.

---

## Part 7 — Build and start (this project only)

Building one image at a time is gentler on a shared server:

```bash
cd ~/outly
COMPOSE_PARALLEL_LIMIT=1 docker compose build
docker compose up -d
```

The build takes about 5–15 minutes. If it stops with `Set NEXT_PUBLIC_... in .env`, that
variable is missing.

**Check the containers:**

```bash
docker compose ps
```

You must see 9 services `Up`: `redis`, `backend` (healthy), `frontend`, `scheduler`,
`rate-controller`, `worker-general`, `worker-events`, `worker-send`, `worker-sync`.

**Check the backend** (use your `BACKEND_HOST_PORT`):

```bash
curl -s http://127.0.0.1:4130/api/v1/health
curl -s http://127.0.0.1:4130/api/v1/ready
```

- First → `{"status":"ok"}`
- Second → `"status":"ready"` with `database` and `redis` both `"ok":true`

`database` false → recheck `DATABASE_URL` (password, port 5432, `postgresql+psycopg://`).

**Check the workers and the queue:**

```bash
docker compose logs --tail=30 scheduler
docker compose logs --tail=30 worker-send
docker compose logs --tail=30 rate-controller
docker compose exec worker-general python -m workers.smoke
```

Expect "Scheduler heartbeat" lines, `ready.` from `worker-send`, and a result from the smoke test
within about 10 seconds. The smoke test only tests the queue; it sends no email.

---

## Part 8 — Add the domain to Caddy

Caddy on this server is one shared service that serves **every** project. A mistake in its
config can take all of them down, so go slowly here and always validate before reloading.
Open `infrastructure/vps/Caddyfile.snippet` for the block to add.

### 8A — Caddy runs directly on the server (this server)

**Result on this server (checked 2026-09-24):** there is no wildcard-certificate block. Each site is
its own explicit host block in `/etc/caddy/Caddyfile` or in a per-site file under `/etc/caddy/sites/`
(pulled in by `import /etc/caddy/sites/*.caddy`), for example
`supa.b2botix.ai { reverse_proxy localhost:8000 }`. Caddy obtains a certificate for each new host
automatically on its first request, so Outly needs only its own file, `/etc/caddy/sites/outly.caddy`. Some
files in that directory are written by an automatic deploy service (owned by `deploy-svc`); hand-made
ones are root-owned, as Outly's should be. The global options block also imports
`custom-domains-global.caddy` (on-demand TLS for customer domains); an explicit host block like Outly's
always wins its own hostname over that catch-all.

**Step 1: see how your existing sites are written.** `/etc/caddy/` contains `Caddyfile`, a `sites`
directory and `custom-domains*.caddy` files. These commands hide anything that looks like a secret:

```bash
grep -vEi 'token|secret|key|password' /etc/caddy/Caddyfile | head -60
ls -la /etc/caddy/sites | head -40
```

Then open **one small existing site file** from `sites/` (for example the one for another
project on a subdomain) with the same `grep -vEi ...` filter in front of it, and copy its style.
Note two things: (a) whether `Caddyfile` has a line such as `import sites/*` (meaning each project
has its own file), and (b) whether there is a wildcard block `*.YOURDOMAIN { tls { dns ... } }`.

**Step 2: back up the Caddyfile** (a copy you can restore from):

```bash
sudo cp -a /etc/caddy/Caddyfile /etc/caddy/Caddyfile.backup-before-outly-$(date +%Y%m%d-%H%M%S)
```

**Step 3: add the Outly site.** Follow the same pattern as your existing sites:

- If `Caddyfile` imports `sites/*`, create a **new file** `/etc/caddy/sites/outly.caddy` containing
  the block from `infrastructure/vps/Caddyfile.snippet` with your real domain
  (ports `4130` for the API and `4131` for the website):

  ```bash
  sudo nano /etc/caddy/sites/outly.caddy
  ```

- If your other subdomains are written as `handle @name { ... }` blocks inside a wildcard
  `*.YOURDOMAIN` block instead, add Outly the same way: a host matcher for `YOUR_DOMAIN` whose `handle`
  routes are the three `handle` lines from the snippet. If you are not sure how, stop and send me the
  filtered output from Step 1; I will write the exact block.

Do not edit or delete any other project's block.

**Step 4: validate (nothing changes yet).** It must end with `Valid configuration`:

```bash
sudo caddy validate --config /etc/caddy/Caddyfile
```

If it prints an error, fix your new block (or restore the backup from Step 2) and validate again.
Never reload until it is valid.

**Step 5: reload Caddy.** A reload does not drop other sites' connections:

```bash
sudo systemctl reload caddy
sudo systemctl status caddy --no-pager | head -5
```

If other sites misbehave after the reload, restore the backup and reload again:

```bash
sudo cp -a /etc/caddy/Caddyfile.backup-before-outly-YYYYMMDD-HHMMSS /etc/caddy/Caddyfile   # use the real backup name
sudo rm -f /etc/caddy/sites/outly.caddy
sudo systemctl reload caddy
```

### 8B — Caddy runs in a Docker container

`127.0.0.1` inside that container is the container itself, so it cannot reach the ports above.
Connect Caddy's container to this project's network instead and address the services by name:

```bash
docker network connect outly_app CADDY_CONTAINER_NAME
```

Then use this block in the Caddyfile:

```text
YOUR_DOMAIN {
	encode gzip
	handle /api/v1/webhooks/* {
		respond "Forbidden" 403
	}
	handle /api/v1/* {
		reverse_proxy backend:8000
	}
	handle {
		reverse_proxy frontend:3000
	}
}
```

Validate and reload from inside the container (your Caddyfile path may differ):

```bash
docker exec CADDY_CONTAINER_NAME caddy validate --config /etc/caddy/Caddyfile
docker exec CADDY_CONTAINER_NAME caddy reload --config /etc/caddy/Caddyfile
```

`docker network connect` lasts until Caddy's container is recreated. To make it permanent, add
`outly_app` as an `external: true` network to Caddy's own Compose file. Do
that change together with whoever maintains it.

### 8C — Test from the internet

In a browser:

- `https://YOUR_DOMAIN/api/v1/health` → `{"status":"ok"}`
- `https://YOUR_DOMAIN` → the website
- `https://YOUR_DOMAIN/api/v1/webhooks/events` → `403`. That is intentional (see "Known limitations").

---

## Part 9 — Test the whole app, then enable sending

In the browser, in order:

1. **Sign up** at `https://YOUR_DOMAIN`, confirm the email, reach onboarding.
2. Create a **workspace**; the dashboard loads with no red errors.
3. **Mailboxes → Connect** your own Gmail / Outlook / SMTP mailbox.
4. **Leads → Imports:** upload a small CSV of 3–5 rows containing **your own** addresses. It must
   reach "completed" (proves the storage bucket and `worker-general`).
5. Create a small **campaign** using that list and mailbox. The review page must show no blocking
   problems. Do not activate it yet.

### Go-live preflight (read-only)

Before turning sending on, run the preflight. It changes nothing and sends nothing; it prints one
line per check and exits non-zero if something would stop real campaigns from working.

```bash
cd ~/outly
docker compose run --rm backend python -m app.core.preflight
```

It checks, among others: `SENDING_WORKER_ENABLED` and `SCHEDULER_ENABLED`, the unsubscribe
settings, `MAILBOX_ENCRYPTION_KEY`, placeholder operator emails, Redis, the rate controller being
`READY`, that migration 0038 is applied and the database grants the app needs exist, and that every
connected mailbox has a daily limit. Fix every `FAIL`. A `WARN` is worth reading: for example
`SEQUENCE_PROGRESSION_ENABLED=false` means **only the first email of each sequence is sent**.
The database checks need the owner/migration database user (one that bypasses row-level security);
with any other user they are reported as unverified rather than guessed.

### Pause / resume rehearsal (staging, with your own mailbox)

The automated tests prove the rules against a real PostgreSQL and the screens against a mock; they
cannot prove a live mailbox. Before using pause/resume on a real campaign, once, with your own
addresses and a staging copy (or a throwaway campaign of 3-5 of your own addresses):

1. Start the campaign, then **Pause** while at least one email is waiting. Confirm no further
   email leaves (`docker compose logs -f worker-send`) and that the pause message says how many were
   already being sent.
2. While paused: change the sending window, edit the wording of an email that has not been sent,
   and add one more of your own addresses (Audience, **Add leads**). Resume must be refused until
   the added lead finishes; use **Retry** if it shows as failed.
3. **Resume.** Waiting emails go out gradually over your sending windows, not all at once, and the
   edited wording is what arrives. Check one real email's body and its unsubscribe footer.
4. Repeat Pause and Resume twice quickly: the second click must change nothing (no duplicate email,
   no second "resumed" in the audit trail).
5. Optional: let one of your addresses finish the sequence, pause, add an email to the end, and
   resume **with** "also send the new emails to leads who already finished the sequence" ticked. That
   address (and only that one, if it has not replied or unsubscribed) receives exactly one new email.
6. Browser checks of the screens against the mock backend: `cd frontend && npm run e2e` (needs the
   Playwright browser download, or `PLAYWRIGHT_CHROME_PATH` pointing at an installed Chrome). Nothing
   there touches a database or sends email.

### Rehearsal before real leads

The preflight proves the configuration. These steps prove the live providers, and nothing here can
be automated. Do them with **your own addresses** and a low limit (the default 50/day is fine):

1. Optionally set the workspace **postal address** and footer message (Dashboard, Email footer).
   Neither is required to activate a campaign; the unsubscribe link is always added.
2. Send a controlled test from each connected mailbox (Gmail, Outlook, SMTP) to an inbox you own
   and check that it arrives. The controlled test is a plain delivery check and has no footer.
3. Activate a campaign of 3-5 of your own addresses and open one of its emails. The footer must
   show an unsubscribe link (and your postal address, if you set one), and the plain-text view must be the real
   message (not "requires an HTML-capable email client"). In Gmail, **Show original** should list
   `List-Unsubscribe` and `List-Unsubscribe-Post`. Outlook (Microsoft Graph) mailboxes carry the
   footer link only, not the header.
4. Watch `docker compose logs -f worker-send`: emails go out one at a time, at least the mailbox
   spacing apart.
5. Click the unsubscribe link in one of those emails and confirm on the page. The address must
   then appear in Suppression, and no further email may be sent to it.
6. Add one deliberately nonexistent address in a second small campaign. After a few minutes the
   delivery-failure notice must show up as a bounce (Dashboard, Deliverability). Bounces are only
   detected on mailboxes with reply detection enabled.
7. Reply to one of your test emails. Within a few minutes it must appear in **Inbox** and that
   lead's follow-ups must stop.
8. Open the mailbox page: **Sending limits** shows the limit, and no hold is active.

Automatic protection: if a mailbox's bounce rate over the last 7 days goes above
`SAFETY_AUTO_HOLD_BOUNCE_RATE` (default 0.05 = 5%) with at least `SAFETY_AUTO_HOLD_MIN_SENT` emails
sent (default 40) it is **held** (`SAFETY_AUTO_HOLD_ENABLED=false` turns this off; would-be holds
are then only logged at INFO). The owner set 30% (`0.30`) on 2026-12-07. The dashboard's
warning/critical colours stay at 2%/5%. Soft bounces, mail loops and group restrictions on
the recipient's side are not counted. Workspace owners, admins and managers get an in-app
notification, and worker-sync logs `MAILBOX_AUTO_HELD`. The mailbox stops sending until a manager
releases the hold on its page, after looking at why the list bounced. Reply sync places the hold, every few minutes. Spam
complaints are not measured (no provider feedback loop is wired), so a complaint rate is not acted
on.

### Enable real sending

Only after steps 1-5 above work, the preflight has no `FAIL`, and the rehearsal is done. From here
emails are **really sent** from connected mailboxes.

```bash
cd ~/outly
nano .env            # change SENDING_WORKER_ENABLED=false to true
docker compose up -d worker-send
```

Activate the small test campaign and watch it:

```bash
docker compose logs -f worker-send     # Ctrl+C stops watching only
```

Check the test emails arrive. Reply to one; within a few minutes the reply should appear in
**Inbox** (`worker-sync` plus the scheduler). Only then use real leads, with low daily limits on
new mailboxes.

### Enable hyper-personalized campaigns (optional)

A Hyper-Personalized campaign writes an individual email for each lead shortly before it is sent
(docs/adr/0011). **Turning it on sends lead data to OpenAI** and fetches each lead's company
website. Read `docs/adr/0012` (what is sent, retention, budgets) and `docs/adr/0013` (website
fetch policy) first; enabling it is your assertion that this is allowed for your customers' data.
Sent to the model: first/last name, company, job title, industry, location, a few other profile
and custom fields, and text from the company website. **Never** the email address, phone number
or LinkedIn URLs.

Do this only after real sending works (above), and after migrations 0026–0029 are applied.

1. Put the key in its **own** file so only the containers that need it can read it (`.env` is
   loaded by every service). Those are `worker-personalization` and, since
   [ADR-0016](../adr/0016-api-process-ai-drafting-and-company-analysis.md), `backend` (interactive
   AI drafting and company analysis; without the file the API reports AI drafting as unavailable
   and everything else works):

   ```bash
   cd ~/outly
   nano .env.personalization      # one line: PERSONALIZATION_OPENAI_API_KEY=sk-...
   chmod 600 .env.personalization
   ```

   Loading it needs Docker Compose 2.24 or newer (`docker compose version`). The file is in
   `.gitignore`; never commit it.
2. In `.env` set `PERSONALIZATION_ENABLED=true` and `PERSONALIZATION_MODEL=` to the OpenAI model
   you want (there is deliberately no default). Optional limits and their defaults are listed in
   `.env.example` (`PERSONALIZATION_DAILY_GENERATION_CAP`, `_DAILY_PREVIEW_CAP`,
   `_DAILY_FETCH_CAP`, `_RPM`, `_LEAD_TIME_SECONDS`, ...). Do **not** put the key in `.env`.
3. Rebuild and start (the API and scheduler need the flag; the API and the new worker have the
   key; the compose file changed, so the backend must be rebuilt):

   ```bash
   docker compose up -d --build backend scheduler worker-general worker-personalization
   docker compose logs --tail=50 worker-personalization
   ```

   The worker refuses to start if the flag is on and the key is missing.
4. In the app: create a **Hyper-Personalized** campaign, save the objective, write a reference
   email, generate samples on the **Personalization** tab and check them. A manager approves them.
   Only then activate a small campaign to your own addresses.

Things to know:

- **Follow-ups need `SEQUENCE_PROGRESSION_ENABLED=true`.** A multi-step personalized campaign
  cannot be activated while it is off.
- **Switching the flag off later stops generation.** Messages already planned stay unsent (they
  are not lost) until it is switched on again; the campaign's Review page shows them as "Waiting".
  Nothing is ever sent without a validated, stored email.
- An email that cannot be written safely after the configured attempts is marked failed and is
  **not sent**; the Review page shows the reason. A lead with too little data receives the
  reference email with normal variable substitution instead.
- Costs are bounded by the per-workspace daily caps and the global `PERSONALIZATION_RPM`, not by
  a currency amount; set them deliberately.
- Logs contain ids, counts and reason codes only, never lead data or generated text.

### Turn the new email editor on or off

The one-document email editor (docs/adr/0029) replaces the Visual/HTML editor in the sequence
step dialog. It is shown only in Chrome, Edge, Brave and Opera; Firefox and Safari keep the
existing editor either way. No migration, no backend setting, nothing in stored emails changes
when you switch: steps keep their content and mode until someone edits and saves them.

The value is compiled into the website, so it takes a frontend rebuild (the backend and
workers are not touched):

```bash
cd ~/outly
nano .env                                   # NEXT_PUBLIC_NEW_EMAIL_EDITOR="true"  (or "false")
docker compose up -d --build frontend
```

Check it: open a campaign's Sequence page in Chrome and open an email step. On: a single editor
with the tool row below the body and no Visual/HTML switch. Off: the Visual/HTML switch is back.
Steps saved while it was on stay HTML steps and open as HTML source in the old editor, with
their layout intact.

---

## Part 10 — Everyday operations

Always run these from `~/outly` (the project name `outly` is fixed in
`docker-compose.yml`), so they affect only this project.

```bash
docker compose ps
docker compose logs --tail=100 backend
docker compose logs -f scheduler
docker compose restart worker-send
docker compose up -d                       # after editing .env
docker compose up -d --build frontend      # after changing any NEXT_PUBLIC_ value
```

**Update to new code**

```bash
cd ~/outly
git pull
COMPOSE_PARALLEL_LIMIT=1 docker compose build
docker compose up -d
```

If the update adds a file in `supabase/migrations/`, review and apply it as its own deliberate step
**before** this (Part 5.1). Never edit or re-run older migrations.

**Stop only this project** (data is safe; it lives in Supabase)

```bash
docker compose down
```

**Backups:** data is in Supabase (use its backups). Keep a copy of `.env`, especially
`MAILBOX_ENCRYPTION_KEY`, somewhere safe outside the server.

**After a reboot:** containers use `restart: unless-stopped`, so they return on their own once Docker
starts.

### Database connection budget

Every backend and worker process keeps its own connection pool, and all of them connect through the Supabase **Session pooler** (port 5432), which only allows as many simultaneous clients as its **Pool size** (Supabase dashboard -> Database -> Connection pooling; often 15). Anything beyond that is refused (`MaxClientsInSessionMode: max clients reached`) and the request fails. **A local dev stack that uses the same Supabase project counts against the same limit.**

- The API pool is `DB_POOL_SIZE` + `DB_MAX_OVERFLOW` from `.env` (default 6 + 0, against a production pooler Pool size of 30). Up to `DB_POOL_SIZE` connections stay open (and hold pooler slots) when idle; any overflow is closed again after a burst, so the next burst waits for new connections. The backend opens its `DB_POOL_SIZE` connections at startup. A connection older than 30 minutes is replaced at its next checkout (`pool_recycle`), which does not free idle slots. There is no ping before use (it cost a round trip on every request): a connection the pooler closed is noticed locally at checkout and replaced, and one that dies unnoticed is retried once when the request starts.
- There are ten worker processes: worker-general 2, worker-send 2, worker-personalization 2 (its own `--concurrency=2`), worker-events 1, worker-sync 1, rate-controller 1, scheduler 1. Each Celery `--concurrency` slot is its own process with its own pool. By default `docker-compose.yml` sets them to `WORKER_DB_POOL_SIZE=0`: no idle connection, one is opened per use and closed on release, so a worker holds a pooler slot only while working. Before this, one idle connection each took 9 of 15 slots and the API could not open its own (`EMAXCONNSESSION`, confirmed in the production log on 2026-10-01).
- Keep (API `DB_POOL_SIZE` + `DB_MAX_OVERFLOW` + connections active in workers + local dev) at or below the pooler Pool size. Raising the Pool size in Supabase is the simplest fix; otherwise lower the API's `DB_POOL_SIZE` / `DB_MAX_OVERFLOW` further (requests hold a connection for milliseconds).
- When the database is unreachable, the API answers `503 service_unavailable` (with `Retry-After`) instead of a generic 500, and the web app retries reads automatically. The backend log line `Database temporarily unavailable: type=... sqlstate=... detail=... pool=...` names the cause: `QueuePool limit` (not enough connections in this process), `MaxClients` (pooler limit reached), `SSL connection`/`server closed` (connection dropped).
- Any process (API, workers, scheduler, rate-controller) that cannot open a database connection logs one line, `DB_CONNECT_FAILED reason=... type=... sqlstate=... detail=...`, where `reason` is `pooler_max_clients` (pooler full, `EMAXCONNSESSION`), `connect_timeout`, `connection_refused` or `connect_failed`. Find them with `docker compose logs --since 1h | grep DB_CONNECT_FAILED`. `GET /api/v1/ready` adds `database_connect_failures_15m`, the count per reason across all processes over the last 15 minutes (kept in Redis). It is informational: it does not make `/ready` fail.
- Moving the app to the Transaction pooler (port 6543) would lift the limit, but it changes how connections behave and is an architecture decision, not a setting.

### Slow pages: measure the database round trips

The server is in Paris and the database in Mumbai, so every round trip between them costs about
130 ms, whatever the query. The backend logs one line per request, without ids or query strings:

```text
REQUEST_TIMING method=GET route=/api/v1/workspaces/{workspace_id}/campaigns status=200 total_ms=283 db_ms=268 queries=11 round_trips=2 connects=0
```

`round_trips` is what to keep low (the COMMIT comes after the response and is not counted).
`connects` is the number of new database connections the request had to wait for. The same numbers
are in the `Server-Timing` response header (browser developer tools, Network, Timing). The slowest requests of the last hour:

```bash
docker compose logs --since 1h --no-log-prefix backend | grep -o 'REQUEST_TIMING.*connects=[0-9]*' \
  | awk '{for (i=1;i<=NF;i++) if ($i ~ /^total_ms=/) print substr($i,10), $0}' | sort -rn | head -20
```

To reproduce the distance on a developer machine, `backend/tests/support/latency.py` runs the API
against a throwaway Postgres 130 ms away, and `frontend/e2e/latency/measure.mjs` opens the main
pages against it and prints requests, round trips and times. Independent reads of an endpoint go
through `read_together` (`backend/app/db/read_together.py`), which sends them in one round trip;
`backend/tests/test_page_round_trips_real_db.py` caps the round trips of the main endpoints.

### Backfill reply matching (I-109, December 2026)

Links stored replies that quote our emails but were left UNRESOLVED, and stops counting delivery
notices as replies. The new worker-sync applies the same matching to recent rows by itself, which
can stop active sequences, so build it, review the dry run, apply, and only then start it. It uses
the `postgres` login in `DATABASE_URL`. The output contains senders and subjects.

```bash
docker compose build worker-sync
run() { docker compose run --rm --no-deps -v "$PWD/backend/scripts/i109_reply_backfill.py:/tmp/i109.py:ro" worker-sync python /tmp/i109.py "$@"; }
run            # dry run, changes nothing
run --apply
docker compose up -d worker-sync
```

`stops_active=1` marks a sequence that will stop. `sequence_stopped_by_it=True` marks a lead whose
sequence a notice had wrongly stopped; the script does not restart it.

### Clean up the inbox (I-110, December 2026)

For every workspace: turns stored "user unknown" notices into hard bounces (suppresses the address,
stops its sequences), links what still matches, then **permanently erases** the body, subject and
participants of stored mail that answers no Outly email. The mail itself stays in the mailbox.
Do the I-109 backfill above first. No migration. The output contains senders and subjects.

```bash
docker compose build backend worker-sync scheduler frontend
docker compose stop worker-sync
run() { docker compose run --rm --no-deps -v "$PWD/backend/scripts/i110_inbox_cleanup.py:/tmp/i110.py:ro" worker-sync python /tmp/i110.py "$@"; }
run            # dry run, changes nothing: review every BOUNCE, MATCH and PURGE line
run --apply
docker compose up -d backend worker-sync scheduler frontend
```

`stops_active=1` marks a sequence that will stop, `newly_suppressed=True` an address that will be
suppressed. Take a database backup first if any PURGE line might be needed. Running it again is safe.

### Mailboxes whose replies are not being read

`docker compose logs --since 1h scheduler | grep SYNC_STALE` lists connected mailboxes with no
complete reply sync in 30 minutes. Until one recovers, replies and bounces to it go unnoticed. The
cause is in the worker-sync log (`reply_sync_failed`).

### Clean up a flooded audit table

Once an hour the scheduler counts the last 24 hours of `audit_events` per action and logs
`AUDIT_VOLUME_HIGH action=... rows_24h=...` for any action above 10,000 (needs migration 0059;
without it, it logs `AUDIT_VOLUME_CHECK_SKIPPED`). Look for it with
`docker compose logs --since 24h scheduler | grep AUDIT_VOLUME`. It means some loop audits every
run: fix that first.

**I-105 (December 2026):** the reconciliation loop wrote 940,000 `message.reconciliation_unsupported`
rows. In this order:

1. Deploy the fixed scheduler and send worker, or the rows come back.
2. Dry run, then apply. It keeps the first row per message, deletes nothing else, and commits in
   small batches while the app keeps running. It uses the `postgres` login in `DATABASE_URL`.

   ```bash
   docker compose cp backend/scripts/i105_audit_cleanup.py worker-general:/tmp/
   docker compose exec worker-general python /tmp/i105_audit_cleanup.py          # changes nothing
   docker compose exec worker-general python /tmp/i105_audit_cleanup.py --apply
   ```

3. Make the space reusable. This runs online, without blocking the app:

   ```bash
   psql "$DB" -c "VACUUM (ANALYZE, VERBOSE) public.audit_events;"
   ```

4. Optional, to make the database itself smaller. `VACUUM FULL` rewrites the table and **locks it**
   until it finishes; everything that audits waits meanwhile, sending included. Run it at a quiet
   moment. `lock_timeout` makes it give up instead of queueing behind a long transaction; then
   simply try again.

   ```bash
   psql "$DB" -c "SET lock_timeout = '5s'" -c "VACUUM FULL ANALYZE public.audit_events;"
   ```

   With no lock at all, use the [pg_repack](https://supabase.com/docs/guides/database/extensions/pg_repack)
   extension instead.

---

## Part 11 — If something goes wrong

| Symptom | What to check |
|---|---|
| `up` says a variable must be set | It is missing in `.env`. |
| `port is already allocated` | Another project uses that host port. Choose different `BACKEND_HOST_PORT` / `FRONTEND_HOST_PORT`, then `up -d` again. |
| `/api/v1/ready` shows `database: false` | Wrong `DATABASE_URL`. Use the Session pooler on port 5432, starting with `postgresql+psycopg://`. |
| `/api/v1/ready` shows `redis: false` | `REDIS_URL` must be `redis://redis:6379/0`. |
| Website loads but every request fails or logs you out | `NEXT_PUBLIC_API_BASE_URL` is wrong. Fix it and rebuild `frontend`. |
| Browser CORS error | `BACKEND_CORS_ORIGINS` must be exactly `https://YOUR_DOMAIN` (no trailing slash). |
| Login works, then 401 errors | `SUPABASE_URL` / JWT secret belong to a different Supabase project than `NEXT_PUBLIC_SUPABASE_*`. |
| Sign-up emails link to `localhost` | Fix the Supabase Site URL (5.3). |
| Gmail `redirect_uri_mismatch` | The Google Console address must exactly match `GOOGLE_REDIRECT_URI`. |
| CSV import stays "pending" | Check `worker-general` logs, the `imports` bucket, and `SUPABASE_SERVICE_ROLE_KEY`. |
| Campaign running but nothing sends | Is `SENDING_WORKER_ENABLED=true`? Check `worker-send` and `rate-controller` logs and mailbox health. |
| Build is killed / server slows down | Out of memory. Stop this project's build, and check `free -h` before retrying. |
| Pages intermittently show "The service is busy" / "Internal server error", or the workspace list does not load | Database connection pressure. See "Database connection budget" above and read the backend log line `Database temporarily unavailable` (it names the cause and the pool state). |
| Caddy `502` | The container is down (`ps`), or the Caddy block has the wrong port or (8B) Caddy is not on the project's network. |
| Caddy cannot get a certificate for the subdomain | The wildcard setup is not covering it. Ask whoever manages Caddy/DNS; do not change other sites' blocks. |

---

## Known limitations

Found while preparing this guide. They are code or design matters, not deployment steps, and were not changed here.

1. **Webhook endpoints (fixed in code, still blocked at Caddy).** The secrets are now real
   settings (`EVENT_WEBHOOK_SECRET`, `GMAIL_WEBHOOK_SECRET`, `MICROSOFT_WEBHOOK_CLIENT_STATE`) and each
   endpoint answers 503 until its secret is set, so they can no longer accept unauthenticated
   events. **Keep the Caddy 403 for `/api/v1/webhooks/*`** until item 2 is also fixed. Replies and
   bounces are collected by mailbox polling (`worker-sync`), which does not need webhooks; Gmail
   Pub/Sub and Graph subscriptions are not implemented (nothing registers them).
2. **Webhook events would not be queued from the containerized backend.**
   `webhooks.py` imports `workers.celery_app`, but the backend image (`backend/Dockerfile`)
   does not contain the `workers` package, so the follow-up `event.process` task is not published, and
   nothing in the scheduler re-queues the stored receipts (`recover_stale_event_processing` in
   `workers/events.py` is defined but never called). The intended fix is small: use the existing
   `get_task_producer()` in `backend/app/services/task_dispatch.py`. Fix it together with item 1
   before enabling webhooks.
3. **Shared server, shared failure.** Other projects share this server's CPU, memory and Docker
   daemon. A memory-hungry neighbour can slow sending; watch `free -h` and `docker stats`.
   Custom SMTP mailboxes may also be throttled by the hosting provider (see
   `docs/product/PROJECT_CONTEXT.md`, sections 103–104); Gmail and Microsoft mailboxes use HTTPS
   and are not affected.
