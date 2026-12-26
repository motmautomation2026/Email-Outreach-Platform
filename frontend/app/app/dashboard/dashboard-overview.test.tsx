import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const { getDashboard } = vi.hoisted(() => ({ getDashboard: vi.fn() }));
vi.mock("@/lib/analytics-api", () => ({ getDashboard }));
vi.mock("@/lib/workspace-context", () => ({ useWorkspace: () => ({ activeWorkspaceId: "ws-1" }) }));

import type { Dashboard, MetricTotals } from "@/types/analytics";

import { DashboardOverview } from "./dashboard-overview";

const totals = (values: Partial<MetricTotals> = {}): MetricTotals => ({
  contacted: 200, sent: 320, replies: 8, auto_replies: 3, bounces: 12, opens: 90, unsubscribes: 1,
  reply_rate: 4, auto_reply_rate: 1.5, bounce_rate: 6, open_rate: 45, unsubscribe_rate: 0.5,
  ...values,
});

const nothing = { mailbox_id: null, campaign_id: null, name: null, count: null, bounce_rate: null, last_sync_at: null };

const dashboard = (values: Partial<Dashboard> = {}): Dashboard => ({
  period: { start_date: "2026-12-20", end_date: "2026-12-26", timezone: "Asia/Kolkata" },
  totals: totals(),
  previous: totals({ contacted: 100, sent: 320, reply_rate: 2.5, bounce_rate: 4 }),
  daily: [
    { date: "2026-12-25", sent: 300, replies: 8, bounces: 12 },
    { date: "2026-12-26", sent: 20, replies: 0, bounces: 0 },
  ],
  attention: [
    { ...nothing, kind: "MAILBOX_ON_HOLD", mailbox_id: "mb-1", name: "a@acme.test" },
    { ...nothing, kind: "CAMPAIGN_HIGH_BOUNCE", campaign_id: "c-1", name: "Alpha", bounce_rate: 6 },
    { ...nothing, kind: "UNREAD_REPLIES", count: 2 },
  ],
  campaigns: [
    { id: "c-1", name: "Alpha", status: "RUNNING", totals: totals(), last_activity_at: "2026-12-26T06:00:00Z" },
    { id: "c-2", name: "Beta", status: "PAUSED", totals: totals({ contacted: 0, sent: 0, reply_rate: 0, bounce_rate: 0 }), last_activity_at: null },
    { id: "c-3", name: "Gamma", status: "COMPLETED", totals: totals({ sent: 900 }), last_activity_at: "2026-12-20T06:00:00Z" },
  ],
  mailboxes: [
    { id: "mb-1", email_address: "a@acme.test", status: "ON_HOLD", sent_today: 12, daily_limit: 40, totals: totals(), last_sync_at: null },
  ],
  latest_replies: [
    { conversation_id: "conv-1", campaign_id: "c-1", campaign_name: "Alpha", sender_name: "Lee", sender_email: "lee@x.test", snippet: "Sounds good", received_at: "2026-12-26T06:00:00Z" },
  ],
  open_tracking_supported: true,
  sync_times_available: true,
  ...values,
});

function show() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <DashboardOverview />
    </QueryClientProvider>,
  );
}

const names = () =>
  within(screen.getByRole("table", { name: "Campaigns" }))
    .getAllByRole("row")
    .slice(1)
    .map((row) => within(row).getByRole("link").textContent);

describe("DashboardOverview", () => {
  beforeEach(() => getDashboard.mockResolvedValue(dashboard()));
  afterEach(() => vi.clearAllMocks());

  it("shows the week's cards, coloured, compared with the week before, from one request", async () => {
    show();
    expect(await screen.findByText("+3 auto-replies (1.5%)")).toBeInTheDocument();
    expect(getDashboard.mock.calls).toEqual([["ws-1", { preset: "7d" }]]);
    expect(screen.getAllByText("4.0%")[0]).toHaveClass("text-emerald-700");
    expect(screen.getAllByText("6.0%")[0]).toHaveClass("text-red-700");
    expect(screen.getByText("100%")).toBeInTheDocument(); // contacted, doubled
    expect(screen.getByText("1.5 pts")).toHaveClass("text-emerald-700"); // more replies
    expect(screen.getByText("2.0 pts")).toHaveClass("text-red-700"); // more bounces
    expect(screen.getByText("approximate")).toBeInTheDocument();
  });

  it("explains a metric behind its question mark", async () => {
    const user = userEvent.setup();
    show();
    await user.click(await screen.findByRole("button", { name: 'What does "Bounce rate" mean?' }));
    expect(screen.getByRole("dialog")).toHaveTextContent(/bounced for good/);
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("links everything that needs attention to where it is fixed", async () => {
    show();
    const link = async (name: RegExp) => (await screen.findByRole("link", { name })).getAttribute("href");
    expect(await link(/a@acme.test: on safety hold/)).toBe("/app/mailboxes/mb-1");
    expect(await link(/Alpha: bounce rate 6.0%/)).toBe("/app/campaigns/c-1/analytics");
    expect(await link(/2 unread replies/)).toBe("/app/inbox?tab=REPLIES&filter=UNREAD");
    expect(await link(/Lee/)).toBe("/app/inbox?tab=REPLIES&cid=conv-1");
    expect(screen.getByText(/Needs attention: bounce rate 6.0%/)).toBeInTheDocument(); // the campaign's flag
  });

  it("sorts campaigns, those without a value last", async () => {
    const user = userEvent.setup();
    show();
    await screen.findByRole("table", { name: "Campaigns" });
    expect(names()).toEqual(["Alpha", "Gamma", "Beta"]); // latest activity first
    await user.click(screen.getByRole("button", { name: "Sent" }));
    expect(names()).toEqual(["Gamma", "Alpha", "Beta"]);
    expect(screen.getByRole("columnheader", { name: "Sent" })).toHaveAttribute("aria-sort", "descending");
    await user.click(screen.getByRole("button", { name: "Reply %" }));
    await user.click(screen.getByRole("button", { name: "Reply %" }));
    expect(names().at(-1)).toBe("Beta");
  });

  it("asks for a custom period once both dates are there and in order", async () => {
    const user = userEvent.setup();
    show();
    await screen.findByText("+3 auto-replies (1.5%)");
    await user.click(screen.getByRole("button", { name: "Custom" }));
    await vi.waitFor(() =>
      expect(getDashboard).toHaveBeenLastCalledWith("ws-1", { preset: "custom", start: "2026-12-20", end: "2026-12-26" }),
    );
    await user.clear(screen.getByLabelText("From"));
    expect(getDashboard).toHaveBeenCalledTimes(2);
    expect(screen.getByText("+3 auto-replies (1.5%)")).toBeInTheDocument(); // the numbers stay
  });

  it("says so when there is nothing yet, or sync times are not known", async () => {
    const none = totals(Object.fromEntries(Object.keys(totals()).map((key) => [key, 0])));
    getDashboard.mockResolvedValue(
      dashboard({ totals: none, previous: none, attention: [], campaigns: [], latest_replies: [], open_tracking_supported: false, sync_times_available: false }),
    );
    show();
    expect(await screen.findByText("Nothing needs your attention right now.")).toBeInTheDocument();
    expect(screen.getByText("No campaign has been started yet.")).toBeInTheDocument();
    expect(screen.getByText("No replies yet.")).toBeInTheDocument();
    expect(screen.getByText("Open tracking is off")).toBeInTheDocument();
    expect(screen.getByText("Unknown")).toBeInTheDocument();
  });

  it("offers to try again after an error", async () => {
    const user = userEvent.setup();
    getDashboard.mockRejectedValueOnce(new Error("boom"));
    show();
    expect(screen.getByLabelText("Loading the dashboard")).toHaveAttribute("aria-busy", "true");
    await user.click(await screen.findByRole("button", { name: "Try again" }));
    expect(await screen.findByText("+3 auto-replies (1.5%)")).toBeInTheDocument();
  });
});
