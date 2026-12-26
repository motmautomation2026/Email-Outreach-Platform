import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("next/navigation", () => ({ useParams: () => ({ campaign_id: "camp-9" }) }));
const { getCampaignAnalytics } = vi.hoisted(() => ({ getCampaignAnalytics: vi.fn() }));
vi.mock("@/lib/analytics-api", () => ({ getCampaignAnalytics }));
vi.mock("@/lib/workspace-context", () => ({ useWorkspace: () => ({ activeWorkspaceId: "ws-1" }) }));

import type { CampaignAnalytics, MetricTotals } from "@/types/analytics";

import { CampaignAnalyticsClient } from "./campaign-analytics-client";

const totals = (values: Partial<MetricTotals> = {}): MetricTotals => ({
  contacted: 100, sent: 180, replies: 2, auto_replies: 1, bounces: 3, opens: 40, unsubscribes: 0,
  reply_rate: 2, auto_reply_rate: 1, bounce_rate: 3, open_rate: 40, unsubscribe_rate: 0,
  ...values,
});

const analytics: CampaignAnalytics = {
  campaign_id: "camp-9",
  period: { start_date: null, end_date: null, timezone: "Asia/Kolkata" },
  totals: totals(),
  previous: null,
  steps: [
    { step_id: "s1", position: 1, subject: "Quick idea", totals: totals({ sent: 100 }) },
    { step_id: "s2", position: 3, subject: null, totals: totals({ sent: 80, contacted: 80, replies: 0, reply_rate: 0 }) },
  ],
  mailboxes: [{ mailbox_id: "mb-1", email_address: "a@acme.test", totals: totals() }],
  open_tracking_supported: true,
};

function show() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <CampaignAnalyticsClient />
    </QueryClientProvider>,
  );
}

describe("CampaignAnalyticsClient", () => {
  afterEach(() => vi.clearAllMocks());

  it("shows all time first: the cards, the steps and the mailboxes, from one request", async () => {
    getCampaignAnalytics.mockResolvedValue(analytics);
    show();
    const steps = within(await screen.findByRole("table", { name: "Steps" })).getAllByRole("row");
    expect(getCampaignAnalytics.mock.calls).toEqual([["ws-1", "camp-9", { preset: "all" }]]);
    expect(steps[1]).toHaveTextContent("Email 1Quick idea10022.0%133.0%");
    expect(steps[2]).toHaveTextContent("Email 2800"); // the wait between them is not an email
    expect(within(screen.getByRole("table", { name: "Mailboxes" })).getByText("a@acme.test")).toBeInTheDocument();
    expect(screen.getAllByText("2.0%")[0]).toHaveClass("text-orange-700");
    expect(screen.queryByText(/vs previous/)).not.toBeInTheDocument();
  });

  it("compares a chosen period with the one before", async () => {
    const user = userEvent.setup();
    getCampaignAnalytics.mockResolvedValue({ ...analytics, previous: totals({ contacted: 50 }) });
    show();
    await user.click(await screen.findByRole("button", { name: "30 days" }));
    await vi.waitFor(() =>
      expect(getCampaignAnalytics).toHaveBeenLastCalledWith("ws-1", "camp-9", { preset: "30d" }),
    );
    expect((await screen.findAllByText(/vs previous/)).length).toBe(5);
  });

  it("offers to try again after an error", async () => {
    const user = userEvent.setup();
    getCampaignAnalytics.mockRejectedValueOnce(new Error("boom")).mockResolvedValue(analytics);
    show();
    await user.click(await screen.findByRole("button", { name: "Try again" }));
    expect(await screen.findByRole("table", { name: "Steps" })).toBeInTheDocument();
  });
});
