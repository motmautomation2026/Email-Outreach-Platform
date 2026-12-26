// I-108: opens the main pages of a running production build against the latency harness
// (backend/tests/support/latency.py) and prints, per page: API requests, database queries
// and round trips, and the time until the last request of the page's load finished.
//
//   cd backend  && python -m tests.support.latency
//   cd frontend && NEXT_PUBLIC_API_BASE_URL=http://127.0.0.1:4020 \
//     NEXT_PUBLIC_SUPABASE_URL=http://127.0.0.1:4020 NEXT_PUBLIC_SUPABASE_ANON_KEY=x \
//     npx next build && npx next start --hostname 127.0.0.1 --port 3120
//   node e2e/latency/measure.mjs [out.json]
//
// "cold" is a first visit in a new browser, "reload" the same address again (the browser
// remembers the workspace list), "warm" a click inside the app from the previous page.

import { writeFileSync } from "node:fs";
import { chromium } from "@playwright/test";

const API = process.env.API_URL ?? "http://127.0.0.1:4020";
const APP = process.env.APP_URL ?? "http://127.0.0.1:3120";
const QUIET_MS = 700; // no API request in flight for this long: the page has loaded

const harness = async () => (await fetch(`${API}/__harness`)).json();
const { workspace, user, campaign, mailbox } = await harness();
const base64Url = (value) => Buffer.from(JSON.stringify(value), "utf8").toString("base64url");
const token = `${base64Url({ alg: "none", typ: "JWT" })}.${base64Url({ sub: user, role: "authenticated", aud: "authenticated", exp: 4102444800 })}.signature`;
const session = {
  access_token: token,
  refresh_token: "refresh",
  token_type: "bearer",
  expires_in: 3600000,
  expires_at: 4102444800,
  user: { id: user, aud: "authenticated", role: "authenticated", email: "owner@acme.test", app_metadata: {}, user_metadata: {}, created_at: "2026-01-01T00:00:00Z" },
};

const campaignUrl = `/app/campaigns/${campaign}`;
const PAGES = [
  ["dashboard", "/app/dashboard"],
  ["campaigns list", "/app/campaigns"],
  ["campaign overview", `${campaignUrl}/overview`],
  ["campaign analytics", `${campaignUrl}/analytics`],
  ["campaign activity", `${campaignUrl}/activity`],
  ["campaign audience + lead sheet", `${campaignUrl}/audience`],
  ["campaign sequence editor", `${campaignUrl}/sequence`],
  ["campaign senders", `${campaignUrl}/senders`],
  ["campaign schedule", `${campaignUrl}/schedule`],
  ["campaign review", `${campaignUrl}/review`],
  ["leads", "/app/leads"],
  ["inbox", "/app/inbox"],
  ["mailboxes", "/app/mailboxes"],
  ["mailbox detail", `/app/mailboxes/${mailbox}`],
];

const browser = await chromium.launch(
  process.env.PLAYWRIGHT_CHROME_PATH ? { executablePath: process.env.PLAYWRIGHT_CHROME_PATH } : {},
);

async function newPage() {
  const context = await browser.newContext({ viewport: { width: 1280, height: 900 } });
  await context.addCookies([
    { name: "sb-127-auth-token", value: `base64-${base64Url(session)}`, domain: "127.0.0.1", path: "/" },
  ]);
  await context.addInitScript((id) => window.localStorage.setItem("active-workspace-id", id), workspace);
  return { context, page: await context.newPage() };
}

async function measure(page, open) {
  const before = await harness();
  const inFlight = new Map();
  const requests = [];
  const started = performance.now();
  let lastEnd = started;
  const isApi = (request) => request.url().startsWith(`${API}/api/`) && request.method() !== "OPTIONS";
  const onRequest = (request) => isApi(request) && inFlight.set(request, performance.now());
  const onDone = async (request) => {
    if (!inFlight.has(request)) return;
    const begin = inFlight.get(request);
    lastEnd = performance.now();
    const end = lastEnd;
    inFlight.delete(request);
    const response = await request.response();
    const timing = response ? ((await response.allHeaders())["server-timing"] ?? "") : "";
    const [, queries = 0, trips = 0] = timing.match(/(\d+) queries, (\d+) round trips/) ?? [];
    requests.push({
      path: request.url().slice(`${API}/api/v1`.length).replaceAll(workspace, "{ws}").replaceAll(campaign, "{id}").replaceAll(mailbox, "{id}"),
      status: response?.status() ?? 0,
      start: Math.round(begin - started),
      ms: Math.round(end - begin),
      server_ms: Number(timing.match(/total;dur=(\d+)/)?.[1] ?? 0),
      queries: Number(queries),
      round_trips: Number(trips),
    });
  };
  page.on("request", onRequest);
  page.on("requestfinished", onDone);
  page.on("requestfailed", onDone);
  await open();
  for (;;) {
    await page.waitForTimeout(50);
    if (inFlight.size === 0 && requests.length > 0 && performance.now() - lastEnd > QUIET_MS) break;
    if (requests.length === 0 && performance.now() - started > 3000) break; // served from cache
    if (performance.now() - started > 60000) break;
  }
  page.removeAllListeners("request");
  page.removeAllListeners("requestfinished");
  page.removeAllListeners("requestfailed");
  const after = await harness();
  return {
    ms: Math.round(requests.length ? lastEnd - started : 0),
    requests: requests.sort((a, b) => a.start - b.start),
    queries: requests.reduce((sum, r) => sum + r.queries, 0),
    // From the proxy: includes BEGIN, COMMIT, pings and connection set-up.
    wire_round_trips: after.round_trips - before.round_trips,
    new_connections: after.connections - before.connections,
  };
}

const results = [];
const only = process.env.ONLY;
for (const [name, path] of PAGES) {
  if (only && !name.includes(only)) continue;
  const { context, page } = await newPage();
  const cold = await measure(page, () => page.goto(`${APP}${path}`, { waitUntil: "commit" }));
  const reload = await measure(page, () => page.goto(`${APP}${path}`, { waitUntil: "commit" }));
  await context.close();
  results.push({ name, cold, reload });
}
// Warm: one long session, moving between pages the way a person does.
if (!only) {
  const { context, page } = await newPage();
  await measure(page, () => page.goto(`${APP}/app/settings/usage`, { waitUntil: "commit" }));
  for (const result of results) {
    const path = PAGES.find(([name]) => name === result.name)[1];
    result.warm = await measure(page, () => page.evaluate((url) => window.next.router.push(url), path));
  }
  await context.close();
}
await browser.close();

const cell = (r) => (r ? `${String(r.requests.length).padStart(4)} ${String(r.queries).padStart(7)} ${String(r.wire_round_trips).padStart(6)} ${String(r.ms).padStart(7)}` : "");
console.log(`${"".padEnd(32)}| cold: req queries  trips      ms | reload: req queries  trips    ms | warm: req queries  trips      ms`);
for (const r of results) console.log(`${r.name.padEnd(32)}|     ${cell(r.cold)}  |      ${cell(r.reload)}  |     ${cell(r.warm)}`);
if (process.env.VERBOSE) {
  for (const r of results) {
    console.log(`\n${r.name}`);
    for (const q of r.cold.requests) console.log(`  +${String(q.start).padStart(5)} ${String(q.ms).padStart(6)} ms  q=${q.queries} rt=${q.round_trips} ${q.status} ${q.path}`);
  }
}
if (process.argv[2]) writeFileSync(process.argv[2], JSON.stringify(results, null, 2));
