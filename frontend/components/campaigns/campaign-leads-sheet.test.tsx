import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

const api = vi.hoisted(() => ({
  getCampaignLeadsSheet: vi.fn(),
  updateCampaignLead: vi.fn(),
  removeCampaignLeads: vi.fn(),
  refreshCampaignLeadData: vi.fn(),
}));
vi.mock("@/lib/campaigns-api", () => api);

const erasure = vi.hoisted(() => ({ bulkDeleteLeads: vi.fn(), BULK_DELETE_PHRASE: "DELETE" }));
vi.mock("@/lib/erasure-api", () => erasure);
vi.mock("@/lib/team-api", () => ({ listTeamMembers: vi.fn().mockResolvedValue([]) }));

const { useWorkspace } = vi.hoisted(() => ({ useWorkspace: vi.fn() }));
vi.mock("@/lib/workspace-context", () => ({ useWorkspace }));

const toast = vi.hoisted(() => vi.fn());
vi.mock("@/components/ui/toast", () => ({ useToast: () => ({ toast }) }));

import { ApiError } from "@/lib/api-client";
import type { CampaignLeadsSheet as Sheet } from "@/types/domain";

import { CampaignLeadsSheet } from "./campaign-leads-sheet";

const ROW = {
  lead_id: "lead-1",
  lead_version: 3,
  email: "sarah@acme.test",
  first_name: "Sarah",
  last_name: "Johnson",
  company: "Acme",
  phone: null,
  values: { "custom.industry": "Software" },
  custom_fields: { industry: "Software", city: "SF" },
  status: "WILL_SEND" as const,
  exclusion_reason: null,
  source: "Q4 list",
  added_at: "2026-12-01T10:00:00Z",
  last_activity_at: null,
  removed_at: null,
  removed_by: null,
  erased: false,
};

function sheet(overrides: Partial<Sheet> = {}): Sheet {
  return {
    campaign_status: "PAUSED",
    editable: true,
    read_only_reason: null,
    can_remove: true,
    columns: [{ key: "custom.industry", label: "industry" }],
    sources: [{ id: "list-1", name: "Q4 list" }],
    counts: { total: 1, will_send: 1, sent: 0, replied: 0, bounced: 0, unsubscribed: 0, excluded: 0, removed: 0, deleted: 0 },
    total: 1,
    limit: 50,
    offset: 0,
    rows: [ROW],
    ...overrides,
  };
}

function renderSheet(role = "OWNER") {
  useWorkspace.mockReturnValue({ activeWorkspaceId: "ws-1", activeWorkspace: { role_code: role } });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <CampaignLeadsSheet workspaceId="ws-1" campaignId="camp-1" />
    </QueryClientProvider>,
  );
}

describe("CampaignLeadsSheet", () => {
  afterEach(() => vi.clearAllMocks());

  it("shows counts and rows, and saves an edited cell on Enter through the lead's version", async () => {
    const user = userEvent.setup();
    api.getCampaignLeadsSheet.mockResolvedValue(sheet());
    api.updateCampaignLead.mockResolvedValue({ id: "lead-1", version: 4 });
    renderSheet();

    expect(await screen.findByText("sarah@acme.test")).toBeInTheDocument();
    expect(screen.getByText("Q4 list", { selector: "span" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Edit Company for sarah@acme.test" }));
    const input = screen.getByRole("textbox", { name: "Company for sarah@acme.test" });
    await user.clear(input);
    await user.type(input, "NewCo{Enter}");

    expect(api.updateCampaignLead).toHaveBeenCalledWith("ws-1", "camp-1", "lead-1", {
      company: "NewCo",
      expected_version: 3,
    });
    expect(await screen.findByText("NewCo")).toBeInTheDocument();
  });

  it("shows which variables are blank and refreshes lead data on request", async () => {
    const user = userEvent.setup();
    const message = "152 of 152 leads have no first name.";
    api.getCampaignLeadsSheet.mockResolvedValue(
      sheet({
        can_refresh: true,
        empty_variables: [
          { code: "variable_empty", message, field_path: "audience", requires_confirmation: true },
        ],
      }),
    );
    api.refreshCampaignLeadData.mockResolvedValue({ queued: true });
    renderSheet();

    expect(await screen.findByRole("alert")).toHaveTextContent(message);
    await user.click(screen.getByRole("button", { name: "Refresh lead data" }));
    expect(api.refreshCampaignLeadData).toHaveBeenCalledWith("ws-1", "camp-1");
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(expect.stringMatching(/not sent yet will use the current/)),
    );
  });

  it("edits a custom field by sending the whole custom_fields object", async () => {
    const user = userEvent.setup();
    api.getCampaignLeadsSheet.mockResolvedValue(sheet());
    api.updateCampaignLead.mockResolvedValue({ id: "lead-1", version: 4 });
    renderSheet();

    await user.click(await screen.findByRole("button", { name: "Columns" }));
    await user.click(screen.getByRole("checkbox", { name: "industry" }));
    await user.click(await screen.findByRole("button", { name: "Edit industry for sarah@acme.test" }));
    const input = screen.getByRole("textbox", { name: "industry for sarah@acme.test" });
    await user.clear(input);
    await user.type(input, "Steel{Enter}");

    expect(api.updateCampaignLead).toHaveBeenCalledWith("ws-1", "camp-1", "lead-1", {
      custom_fields: { industry: "Steel", city: "SF" },
      expected_version: 3,
    });
  });

  it("rolls the cell back and explains when the save is refused", async () => {
    const user = userEvent.setup();
    api.getCampaignLeadsSheet.mockResolvedValue(sheet());
    api.updateCampaignLead.mockRejectedValue(
      new ApiError("Enter a valid phone number", 422, "validation_error", "req-1"),
    );
    renderSheet();

    await user.click(await screen.findByRole("button", { name: "Edit Company for sarah@acme.test" }));
    const input = screen.getByRole("textbox", { name: "Company for sarah@acme.test" });
    await user.clear(input);
    await user.type(input, "Broken{Enter}");

    await waitFor(() => expect(toast).toHaveBeenCalledWith("Enter a valid phone number", "error"));
    expect(screen.queryByText("Broken")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Edit Company for sarah@acme.test" })).toHaveTextContent("Acme");
    // Refetched, so the next edit uses a fresh lead_version.
    await waitFor(() => expect(api.getCampaignLeadsSheet).toHaveBeenCalledTimes(2));
  });

  it("is read-only with a hint while the campaign is running", async () => {
    api.getCampaignLeadsSheet.mockResolvedValue(
      sheet({ campaign_status: "RUNNING", editable: false, read_only_reason: "Pause the campaign to edit leads" }),
    );
    renderSheet();

    expect(await screen.findByText("Pause the campaign to edit leads")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Edit / })).not.toBeInTheDocument();
  });

  it("removes selected leads from the campaign after confirming", async () => {
    const user = userEvent.setup();
    api.getCampaignLeadsSheet.mockResolvedValue(sheet());
    api.removeCampaignLeads.mockResolvedValue({ requested: 1, removing: 1, skipped: 0 });
    renderSheet();

    await user.click(await screen.findByRole("checkbox", { name: "Select sarah@acme.test" }));
    await user.click(screen.getByRole("button", { name: "Remove from campaign" }));
    const dialog = screen.getByRole("dialog");
    await user.click(within(dialog).getByRole("button", { name: "Remove from campaign" }));

    expect(api.removeCampaignLeads).toHaveBeenCalledWith("ws-1", "camp-1", ["lead-1"]);
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Removing 1 lead from the campaign."));
  });

  it("asks for the typed count before deleting more than 50 leads", async () => {
    const user = userEvent.setup();
    api.getCampaignLeadsSheet.mockResolvedValue(sheet());
    erasure.bulkDeleteLeads.mockResolvedValue({
      dry_run: true, matched: 51, in_active_campaigns: 0, deleted: 0, skipped: 0, skipped_reasons: {},
    });
    renderSheet();

    await user.click(await screen.findByRole("checkbox", { name: "Select sarah@acme.test" }));
    await user.click(screen.getByRole("button", { name: "More actions for selected leads" }));
    await user.click(screen.getByRole("menuitem", { name: "Delete permanently" }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent(
      "This erases the lead from Outly everywhere, including other campaigns and lists. It can't be undone.",
    );
    const confirm = within(dialog).getByRole("button", { name: "Delete permanently" });
    await user.type(within(dialog).getByRole("textbox"), "DELETE");
    expect(confirm).toBeDisabled();
    await user.clear(within(dialog).getByRole("textbox"));
    await user.type(within(dialog).getByRole("textbox"), "51");
    expect(confirm).toBeEnabled();
  });

  it("shows current leads by default and the removed and deleted ones behind their own tab", async () => {
    const user = userEvent.setup();
    api.getCampaignLeadsSheet.mockImplementation((_ws: string, _c: string, params: { view?: string }) =>
      Promise.resolve(
        params.view === "removed"
          ? sheet({
              rows: [
                {
                  ...ROW,
                  status: "DELETED",
                  erased: true,
                  removal_reason: "deleted",
                  removed_at: "2026-12-22T09:49:00Z",
                },
              ],
            })
          : sheet(),
      ),
    );
    renderSheet();

    await screen.findByText("sarah@acme.test");
    expect(api.getCampaignLeadsSheet).toHaveBeenLastCalledWith(
      "ws-1", "camp-1", expect.objectContaining({ view: "current" }),
    );
    expect(screen.getByRole("button", { name: /In campaign/ })).toHaveAttribute("aria-pressed", "true");

    await user.click(screen.getByRole("button", { name: /Removed & deleted/ }));
    await waitFor(() =>
      expect(api.getCampaignLeadsSheet).toHaveBeenLastCalledWith(
        "ws-1", "camp-1", expect.objectContaining({ view: "removed", offset: 0 }),
      ),
    );
    expect(await screen.findByText("Deleted from Outly")).toBeInTheDocument();
    expect(screen.getByText("Removed by")).toBeInTheDocument();
    expect(screen.getByText("When")).toBeInTheDocument();
  });

  it("uses plain status labels with a short explanation", async () => {
    api.getCampaignLeadsSheet.mockResolvedValue(sheet());
    renderSheet();
    const badge = await screen.findByTitle(/next email/i);
    expect(badge).toHaveTextContent("Will send");
  });

  it("shows email, name, company, status, source and added by default; the rest via Columns", async () => {
    api.getCampaignLeadsSheet.mockResolvedValue(sheet());
    renderSheet();
    await screen.findByText("sarah@acme.test");
    const headers = screen.getAllByRole("columnheader").map((h) => h.textContent?.trim());
    expect(headers).toEqual(["", "Email", "First name", "Last name", "Company", "Status", "Source", "Added"]);
  });

  it("makes Remove from campaign the main action and keeps Delete permanently in More", async () => {
    const user = userEvent.setup();
    api.getCampaignLeadsSheet.mockResolvedValue(sheet());
    renderSheet();
    await user.click(await screen.findByRole("checkbox", { name: "Select sarah@acme.test" }));
    expect(screen.getByRole("button", { name: "Remove from campaign" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Delete/ })).not.toBeInTheDocument();
  });

  it("explains an empty campaign", async () => {
    api.getCampaignLeadsSheet.mockResolvedValue(
      sheet({ rows: [], total: 0, counts: { ...sheet().counts, total: 0, will_send: 0 } }),
    );
    renderSheet();
    expect(await screen.findByText("No leads in this campaign yet")).toBeInTheDocument();
  });

  it("offers to clear a search that matches nothing", async () => {
    const user = userEvent.setup();
    api.getCampaignLeadsSheet.mockImplementation((_ws: string, _c: string, params: { q?: string }) =>
      Promise.resolve(params.q ? sheet({ rows: [], total: 0 }) : sheet()),
    );
    renderSheet();
    await screen.findByText("sarah@acme.test");
    await user.type(screen.getByRole("textbox", { name: "Search leads" }), "zzz");
    expect(await screen.findByText("No leads match your search or filters.")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Clear filters" }));
    expect(await screen.findByText("sarah@acme.test")).toBeInTheDocument();
  });

  it("points to the removed and deleted leads when most of the campaign is gone", async () => {
    const user = userEvent.setup();
    api.getCampaignLeadsSheet.mockResolvedValue(
      sheet({ counts: { ...sheet().counts, total: 96, will_send: 2, deleted: 94 } }),
    );
    renderSheet();
    expect(await screen.findByText(/94 leads were removed or deleted from this campaign/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Show them" }));
    await waitFor(() =>
      expect(api.getCampaignLeadsSheet).toHaveBeenLastCalledWith(
        "ws-1", "camp-1", expect.objectContaining({ view: "removed" }),
      ),
    );
  });
});
