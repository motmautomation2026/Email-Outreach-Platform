import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("next/navigation", () => ({
  useParams: () => ({ campaign_id: "camp-1" }),
  usePathname: () => "/app/campaigns/camp-1/sequence",
}));

const api = vi.hoisted(() => ({ getCampaign: vi.fn(), getPreflight: vi.fn() }));
vi.mock("@/lib/campaigns-api", () => api);

const { useWorkspace } = vi.hoisted(() => ({ useWorkspace: vi.fn() }));
vi.mock("@/lib/workspace-context", () => ({ useWorkspace }));

import CampaignLayout from "./layout";

function renderLayout(
  campaignType?: "STANDARD" | "HYPER_PERSONALIZED",
  extra: Record<string, unknown> = {},
) {
  useWorkspace.mockReturnValue({ activeWorkspaceId: "ws-1", activeWorkspace: { role_code: "MEMBER" } });
  api.getCampaign.mockResolvedValue({
    id: "camp-1",
    name: "Founders",
    description: null,
    status: "DRAFT",
    ...(campaignType ? { campaign_type: campaignType } : {}),
    ...extra,
  });
  api.getPreflight.mockResolvedValue({ ready: false, errors: [], warnings: [] });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <CampaignLayout>
        <div>page body</div>
      </CampaignLayout>
    </QueryClientProvider>,
  );
}

async function tabLabels() {
  const nav = await screen.findByRole("navigation");
  return within(nav)
    .getAllByRole("link")
    .map((link) => link.textContent);
}

describe("Campaign shell", () => {
  afterEach(() => vi.clearAllMocks());

  it("has no separate Personalization tab: hyper-personalized campaigns author it on Sequence", async () => {
    renderLayout("HYPER_PERSONALIZED");
    // Same tabs as any campaign (ADR-0016 merged Personalization into Sequence).
    expect(await tabLabels()).toEqual([
      "Overview",
      "Analytics",
      "Activity",
      "Audience",
      "Sequence",
      "Senders",
      "Schedule",
      "Review",
    ]);
    expect(screen.getByText("Hyper-Personalized")).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Personalization" })).not.toBeInTheDocument();
  });

  it("leaves standard campaigns unchanged", async () => {
    renderLayout("STANDARD");
    expect(await tabLabels()).toEqual([
      "Overview",
      "Analytics",
      "Activity",
      "Audience",
      "Sequence",
      "Senders",
      "Schedule",
      "Review",
    ]);
    expect(screen.queryByText("Hyper-Personalized")).not.toBeInTheDocument();
  });

  it("shows the bounce rate and which sender is on hold, on every tab", async () => {
    renderLayout("STANDARD", {
      bounce_stats: {
        contacted: 40,
        bounced: 8,
        bounce_rate: 20,
        top_reasons: [{ label: "Address or domain doesn't exist", count: 8 }],
      },
      bounce_hold: { mailboxes: [{ id: "mb-1", email_address: "a@acme.test" }], waiting: 3 },
    });

    const rate = await screen.findByText("20.0%");
    expect(rate).toHaveClass("text-red-700");
    expect(rate.closest("p")).toHaveAttribute(
      "title",
      expect.stringContaining("8 of 40 leads emailed"),
    );
    expect(
      screen.getByText("Sending paused: mailbox a@acme.test is on hold for bounces."),
    ).toBeInTheDocument();
    expect(screen.getByText(/3 emails waiting/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "a@acme.test" })).toHaveAttribute(
      "href",
      "/app/mailboxes/mb-1",
    );
  });

  it("renames from the header menu, for roles that may edit", async () => {
    renderLayout("STANDARD");
    await userEvent.click(await screen.findByRole("button", { name: "Campaign actions" }));
    await userEvent.click(screen.getByRole("menuitem", { name: "Rename" }));
    expect(screen.getByRole("dialog", { name: "Rename campaign" })).toBeInTheDocument();
    cleanup();

    renderLayout("STANDARD", { is_activated: true }); // MEMBER: activated campaigns are managers'
    await tabLabels();
    expect(screen.queryByRole("button", { name: "Campaign actions" })).not.toBeInTheDocument();
  });

  it("mounts the tab while the campaign still loads, so its requests start at once", async () => {
    renderLayout("STANDARD");
    expect(screen.getByText("page body")).toBeInTheDocument();
    expect(screen.queryByRole("navigation")).not.toBeInTheDocument();
    expect(await tabLabels()).toContain("Overview");
    expect(screen.getByText("page body")).toBeInTheDocument();
  });

  it("asks for the preflight of a draft only", async () => {
    renderLayout("STANDARD", { status: "RUNNING" });
    await tabLabels();
    expect(api.getPreflight).not.toHaveBeenCalled();
    cleanup();
    renderLayout("STANDARD");
    await waitFor(() => expect(api.getPreflight).toHaveBeenCalledOnce());
  });

  it("treats an older server response without a type as standard", async () => {
    renderLayout(undefined);
    expect(await tabLabels()).not.toContain("Personalization");
  });
});
