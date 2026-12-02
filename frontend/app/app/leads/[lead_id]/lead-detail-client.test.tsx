import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "@/lib/api-client";
import type { LeadDetail } from "@/types/domain";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
}));

const { getLead, updateLead } = vi.hoisted(() => ({
  getLead: vi.fn(),
  updateLead: vi.fn(),
}));

vi.mock("@/lib/leads-api", () => ({
  getLead,
  updateLead,
  archiveLead: vi.fn(),
  unarchiveLead: vi.fn(),
  createLead: vi.fn(),
  addLeadListMember: vi.fn(),
  listLeadLists: vi.fn(),
}));
vi.mock("@/lib/erasure-api", () => ({ eraseLead: vi.fn() }));
// Their own queries are tested elsewhere.
vi.mock("@/components/leads/lead-campaign-history", () => ({
  LeadCampaignHistory: () => null,
}));
vi.mock("@/components/leads/lead-activity", () => ({
  LeadActivityTimeline: () => null,
}));

const { useWorkspace } = vi.hoisted(() => ({ useWorkspace: vi.fn() }));
vi.mock("@/lib/workspace-context", () => ({ useWorkspace }));

import { LeadDetailClient } from "./lead-detail-client";

const lead: LeadDetail = {
  id: "lead-1",
  workspace_id: "ws-1",
  email: "ada@example.com",
  canonical_address: "ada@example.com",
  normalization_version: 1,
  first_name: "Ada",
  last_name: "Lovelace",
  company: "Analytical",
  title: "Engineer",
  phone: null,
  department: null,
  experience_years: 7,
  linkedin_url: null,
  website: null,
  city: "London",
  state: null,
  country: null,
  company_website: null,
  company_industry: null,
  company_founded_year: null,
  company_linkedin_url: null,
  custom_fields: { tier: "gold", seats: 12 },
  status: "ACTIVE",
  validation_status: "UNKNOWN",
  validated_at: null,
  contact_revision: 1,
  archived_at: null,
  erased_at: null,
  version: 4,
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
  lists: [],
};

function setup(role: string, overrides: Partial<LeadDetail> = {}) {
  useWorkspace.mockReturnValue({
    activeWorkspaceId: "ws-1",
    activeWorkspace: { role_code: role },
  });
  getLead.mockResolvedValue({ ...lead, ...overrides });
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <LeadDetailClient leadId="lead-1" />
    </QueryClientProvider>,
  );
}

async function openEdit() {
  await userEvent.click(await screen.findByRole("button", { name: "Edit" }));
  return screen.findByRole("dialog");
}

describe("LeadDetailClient edit", () => {
  afterEach(() => vi.clearAllMocks());

  it("hides Edit from a viewer", async () => {
    setup("VIEWER");
    expect(await screen.findByText("ada@example.com", { selector: "dd" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Edit" })).not.toBeInTheDocument();
  });

  it("shows Edit to a member, also for an archived lead, but not an erased one", async () => {
    setup("MEMBER", { status: "ARCHIVED", archived_at: "2026-02-01T00:00:00Z" });
    expect(await screen.findByRole("button", { name: "Edit" })).toBeInTheDocument();
  });

  it("hides Edit for an erased lead", async () => {
    setup("OWNER", {
      status: "ARCHIVED",
      archived_at: "2026-02-01T00:00:00Z",
      erased_at: "2026-02-01T00:00:00Z",
    });
    expect(await screen.findByText(/data was erased/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Edit" })).not.toBeInTheDocument();
  });

  it("prefills the create form and saves with PATCH + expected_version", async () => {
    setup("MEMBER");
    updateLead.mockResolvedValue({ ...lead, first_name: "Augusta", version: 5 });
    const dialog = await openEdit();

    expect(within(dialog).getByLabelText(/Email/)).toHaveValue("ada@example.com");
    expect(within(dialog).getByLabelText("First name")).toHaveValue("Ada");
    expect(within(dialog).getByLabelText("City")).toHaveValue("London");
    expect(within(dialog).getByText(/keep the email and details captured/)).toBeInTheDocument();
    expect(within(dialog).queryByText(/Add to list/)).not.toBeInTheDocument();

    const first = within(dialog).getByLabelText("First name");
    await userEvent.clear(first);
    await userEvent.type(first, "Augusta");
    await userEvent.click(within(dialog).getByRole("button", { name: "Save changes" }));

    expect(updateLead).toHaveBeenCalledTimes(1);
    const [ws, id, payload] = updateLead.mock.calls[0];
    expect([ws, id]).toEqual(["ws-1", "lead-1"]);
    expect(payload).toMatchObject({
      first_name: "Augusta",
      last_name: "Lovelace",
      experience_years: 7,
      expected_version: 4,
    });
    // Unchanged email and custom fields are not sent.
    expect(payload).not.toHaveProperty("email");
    expect(payload).not.toHaveProperty("custom_fields");
  });

  it("sends a changed email", async () => {
    setup("MEMBER");
    updateLead.mockResolvedValue({ ...lead, email: "ada@new.example", version: 5 });
    const dialog = await openEdit();
    const email = within(dialog).getByLabelText(/Email/);
    await userEvent.clear(email);
    await userEvent.type(email, "ada@new.example");
    await userEvent.click(within(dialog).getByRole("button", { name: "Save changes" }));
    expect(updateLead.mock.calls[0][2]).toMatchObject({ email: "ada@new.example" });
  });

  it("explains a stale version (409)", async () => {
    setup("MEMBER");
    updateLead.mockRejectedValue(
      new ApiError("Lead was modified by another request", 409, "version_conflict", null),
    );
    const dialog = await openEdit();
    await userEvent.click(within(dialog).getByRole("button", { name: "Save changes" }));
    expect(
      await within(dialog).findByText(
        "This lead was changed by someone else. Reload to see the latest version.",
      ),
    ).toBeInTheDocument();
  });

  it("puts an email 422 on the email field and other 422s in the alert", async () => {
    setup("MEMBER");
    updateLead.mockRejectedValueOnce(
      new ApiError("Email domain is invalid", 422, "validation_error", null),
    );
    const dialog = await openEdit();
    await userEvent.click(within(dialog).getByRole("button", { name: "Save changes" }));
    expect(await within(dialog).findByText("Email domain is invalid")).toBeInTheDocument();
    expect(within(dialog).getByLabelText(/Email/)).toHaveAttribute("aria-invalid", "true");

    updateLead.mockRejectedValueOnce(
      new ApiError("LinkedIn must be a linkedin.com URL", 422, "validation_error", null),
    );
    await userEvent.click(within(dialog).getByRole("button", { name: "Save changes" }));
    expect(
      await within(dialog).findByText("LinkedIn must be a linkedin.com URL"),
    ).toBeInTheDocument();
    expect(within(dialog).getByLabelText(/Email/)).toHaveAttribute("aria-invalid", "false");
  });

  it("prefills custom field rows and sends them only after a change", async () => {
    setup("MEMBER");
    updateLead.mockResolvedValue({ ...lead, version: 5 });
    const dialog = await openEdit();
    expect(within(dialog).getByLabelText("Custom field 1 name")).toHaveValue("tier");
    expect(within(dialog).getByLabelText("Custom field 1 value")).toHaveValue("gold");
    expect(within(dialog).getByLabelText("Custom field 2 value")).toHaveValue("12");

    // Add a row, then remove the original "tier" row.
    await userEvent.click(within(dialog).getByRole("button", { name: "Add custom field" }));
    await userEvent.type(within(dialog).getByLabelText("Custom field 3 name"), "plan");
    await userEvent.type(within(dialog).getByLabelText("Custom field 3 value"), "pro");
    await userEvent.click(within(dialog).getByRole("button", { name: "Remove custom field 1" }));
    await userEvent.click(within(dialog).getByRole("button", { name: "Save changes" }));

    // The untouched number keeps its type.
    expect(updateLead.mock.calls[0][2].custom_fields).toEqual({ seats: 12, plan: "pro" });
  });

  it("blocks unnamed or duplicate custom fields before saving", async () => {
    setup("MEMBER");
    const dialog = await openEdit();
    await userEvent.click(within(dialog).getByRole("button", { name: "Add custom field" }));
    await userEvent.type(within(dialog).getByLabelText("Custom field 3 name"), "tier");
    await userEvent.click(within(dialog).getByRole("button", { name: "Save changes" }));
    expect(await within(dialog).findByText('Custom field "tier" is listed twice.')).toBeInTheDocument();

    await userEvent.clear(within(dialog).getByLabelText("Custom field 3 name"));
    await userEvent.type(within(dialog).getByLabelText("Custom field 3 value"), "orphan");
    await userEvent.click(within(dialog).getByRole("button", { name: "Save changes" }));
    expect(await within(dialog).findByText("Every custom field needs a name.")).toBeInTheDocument();
    expect(updateLead).not.toHaveBeenCalled();
  });
});
