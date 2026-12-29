import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

const { push, replace, nav } = vi.hoisted(() => ({
  push: vi.fn(),
  replace: vi.fn(),
  nav: { search: "" },
}));

vi.mock("next/navigation", () => ({
  usePathname: () => "/app/leads",
  useRouter: () => ({ push, replace }),
  useSearchParams: () => new URLSearchParams(nav.search),
}));

const {
  createLead,
  listLeadLists,
  listLeads,
  bulkArchiveLeads,
  bulkUnarchiveLeads,
  addLeadListMember,
  createLeadList,
  updateLead,
} = vi.hoisted(() => ({
  createLead: vi.fn(),
  listLeadLists: vi.fn(),
  listLeads: vi.fn(),
  bulkArchiveLeads: vi.fn(),
  bulkUnarchiveLeads: vi.fn(),
  addLeadListMember: vi.fn(),
  createLeadList: vi.fn(),
  updateLead: vi.fn(),
}));

vi.mock("@/lib/leads-api", async (importOriginal) => ({
  LEAD_SORTS: (await importOriginal<typeof import("@/lib/leads-api")>()).LEAD_SORTS,
  createLead,
  listLeadLists,
  listLeads,
  bulkArchiveLeads,
  bulkUnarchiveLeads,
  addLeadListMember,
  createLeadList,
  updateLead,
}));

const { bulkDeleteLeads } = vi.hoisted(() => ({ bulkDeleteLeads: vi.fn() }));
vi.mock("@/lib/erasure-api", () => ({ bulkDeleteLeads, BULK_DELETE_PHRASE: "DELETE" }));

const { useWorkspace } = vi.hoisted(() => ({ useWorkspace: vi.fn() }));

vi.mock("@/lib/workspace-context", () => ({ useWorkspace }));

import { ApiError } from "@/lib/api-client";

import { LeadsPageClient } from "./leads-page-client";

// Every profile field is present on the wire, null when not provided.
const emptyProfile = {
  phone: null,
  department: null,
  experience_years: null,
  linkedin_url: null,
  website: null,
  city: null,
  state: null,
  country: null,
  company_website: null,
  company_industry: null,
  company_founded_year: null,
  company_linkedin_url: null,
};

function renderWithClient(ui: React.ReactElement) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(<QueryClientProvider client={client}>{ui}</QueryClientProvider>);
}

function mockWorkspace(roleCode: string) {
  useWorkspace.mockReturnValue({
    activeWorkspaceId: "ws-1",
    activeWorkspace: { role_code: roleCode },
  });
}

describe("LeadsPageClient", () => {
  afterEach(() => {
    vi.clearAllMocks();
    nav.search = "";
  });

  it("shows an empty read-only page for a viewer", async () => {
    mockWorkspace("VIEWER");
    listLeads.mockResolvedValue({ items: [], next_cursor: null });
    listLeadLists.mockResolvedValue({ items: [], next_cursor: null });

    renderWithClient(<LeadsPageClient />);

    expect(await screen.findByText("No leads yet")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /add lead/i })).not.toBeInTheDocument();
  });

  it("lets a member create a lead without fetching all records", async () => {
    mockWorkspace("MEMBER");
    listLeads.mockResolvedValue({ items: [], next_cursor: null });
    listLeadLists.mockResolvedValue({
      items: [
        {
          id: "list-1",
          workspace_id: "ws-1",
          name: "Founders",
          archived_at: null,
          membership_revision: 1,
          member_count: 0,
          version: 1,
          created_at: "2026-01-01T00:00:00Z",
          updated_at: "2026-01-01T00:00:00Z",
        },
      ],
      next_cursor: null,
    });
    createLead.mockResolvedValue({
      id: "lead-1",
      workspace_id: "ws-1",
      email: "ada@example.com",
      canonical_address: "ada@example.com",
      normalization_version: 1,
      first_name: "Ada",
      last_name: "Lovelace",
      company: null,
      title: null,
      ...emptyProfile,
      custom_fields: {},
      status: "ACTIVE",
      validation_status: "UNKNOWN",
      validated_at: null,
      contact_revision: 1,
      archived_at: null,
      version: 1,
      created_at: "2026-01-01T00:00:00Z",
      updated_at: "2026-01-01T00:00:00Z",
    });

    const user = userEvent.setup();
    renderWithClient(<LeadsPageClient />);

    await user.click(await screen.findByRole("button", { name: /add lead/i }));
    await user.type(screen.getByLabelText(/email/i), "ada@example.com");
    await user.type(screen.getByLabelText(/first name/i), "Ada");
    await user.click(await screen.findByRole("checkbox", { name: "Founders" }));
    await user.click(screen.getByRole("button", { name: /create lead/i }));

    await waitFor(() =>
      expect(createLead).toHaveBeenCalledWith("ws-1", {
        email: "ada@example.com",
        first_name: "Ada",
        last_name: null,
        company: null,
        title: null,
        ...emptyProfile,
        custom_fields: {},
      }),
    );
    await waitFor(() =>
      expect(addLeadListMember).toHaveBeenCalledWith("ws-1", "list-1", "lead-1"),
    );
    expect(listLeads).toHaveBeenCalledWith(
      "ws-1",
      expect.objectContaining({ limit: 25 }),
    );
  });

  it("sends profile fields as trimmed strings, numbers, or null", async () => {
    mockWorkspace("MEMBER");
    listLeads.mockResolvedValue({ items: [], next_cursor: null });
    listLeadLists.mockResolvedValue({ items: [], next_cursor: null });
    createLead.mockResolvedValue({});

    const user = userEvent.setup();
    renderWithClient(<LeadsPageClient />);

    await user.click(await screen.findByRole("button", { name: /add lead/i }));
    // Required fields render a trailing "*" as part of the label text.
    await user.type(screen.getByLabelText("Email*"), "ada@example.com");
    await user.type(screen.getByLabelText("Job title"), "Founder");
    await user.type(screen.getByLabelText("Phone"), "  +44 20 7946 0958 ");
    await user.type(screen.getByLabelText("Experience (years)"), "7");
    await user.type(screen.getByLabelText("City"), "Berlin");
    await user.type(screen.getByLabelText("Company founded year"), "1999");
    await user.type(screen.getByLabelText("Company website"), "acme.example.com");
    await user.click(screen.getByRole("button", { name: /create lead/i }));

    await waitFor(() =>
      expect(createLead).toHaveBeenCalledWith("ws-1", {
        email: "ada@example.com",
        first_name: null,
        last_name: null,
        company: null,
        title: "Founder",
        ...emptyProfile,
        phone: "+44 20 7946 0958",
        experience_years: 7,
        city: "Berlin",
        company_founded_year: 1999,
        company_website: "acme.example.com",
        custom_fields: {},
      }),
    );
  });

  it("shows job title, location and company columns for existing leads", async () => {
    mockWorkspace("MEMBER");
    listLeads.mockResolvedValue({
      items: [
        {
          id: "lead-1",
          email: "ada@example.com",
          first_name: "Ada",
          last_name: "Lovelace",
          company: "Analytical Engines",
          title: "Founder",
          ...emptyProfile,
          city: "London",
          country: "United Kingdom",
          list_count: 0,
          created_at: "2026-01-01T00:00:00Z",
        },
        {
          id: "lead-2",
          email: "grace@example.com",
          first_name: "Grace",
          last_name: "Hopper",
          company: null,
          title: null,
          ...emptyProfile,
          list_count: 0,
          created_at: "2026-01-01T00:00:00Z",
        },
      ],
      next_cursor: null,
    });
    listLeadLists.mockResolvedValue({ items: [], next_cursor: null });

    renderWithClient(<LeadsPageClient />);

    expect(await screen.findByText("London, United Kingdom")).toBeInTheDocument();
    expect(screen.getByText("Founder")).toBeInTheDocument();
    expect(screen.getByRole("columnheader", { name: "Job title" })).toBeInTheDocument();
    expect(screen.getByRole("columnheader", { name: "Location" })).toBeInTheDocument();
  });

  describe("bulk actions", () => {
    function lead(id: string, email: string, archived = false, erased = false) {
      return {
        id,
        workspace_id: "ws-1",
        email,
        canonical_address: email,
        normalization_version: 1,
        first_name: erased ? null : "Ada",
        last_name: null,
        company: null,
        title: null,
        ...emptyProfile,
        custom_fields: {},
        status: archived ? "ARCHIVED" : "ACTIVE",
        validation_status: "UNKNOWN",
        validated_at: null,
        contact_revision: 1,
        archived_at: archived ? "2026-02-01T00:00:00Z" : null,
        erased_at: erased ? "2026-02-01T00:00:00Z" : null,
        version: 5,
        created_at: "2026-01-01T00:00:00Z",
        updated_at: "2026-01-01T00:00:00Z",
        list_count: 0,
      };
    }

    it("archives the selected leads after confirmation", async () => {
      mockWorkspace("MEMBER");
      listLeadLists.mockResolvedValue({ items: [], next_cursor: null });
      listLeads.mockResolvedValue({
        items: [lead("l1", "a@x.test"), lead("l2", "b@x.test")],
        next_cursor: null,
      });
      bulkArchiveLeads.mockResolvedValue({ results: [], succeeded: 1, failed: 0 });
      const user = userEvent.setup();
      renderWithClient(<LeadsPageClient />);

      await user.click(await screen.findByRole("checkbox", { name: "Select b@x.test" }));
      await user.click(screen.getByRole("button", { name: "Archive selected" }));
      expect(bulkArchiveLeads).not.toHaveBeenCalled();
      await user.click(await screen.findByRole("button", { name: "Archive" }));

      await waitFor(() =>
        expect(bulkArchiveLeads).toHaveBeenCalledWith("ws-1", [
          { id: "l2", expected_version: 5 },
        ]),
      );
    });

    it("creates a list from the selected leads, skipping archived ones", async () => {
      mockWorkspace("MEMBER");
      listLeadLists.mockResolvedValue({ items: [], next_cursor: null });
      listLeads.mockResolvedValue({
        items: [lead("l1", "a@x.test"), lead("l2", "b@x.test"), lead("l3", "c@x.test", true)],
        next_cursor: null,
      });
      createLeadList.mockResolvedValue({ id: "new-list", name: "Prospects" });
      addLeadListMember.mockResolvedValue(undefined);
      const user = userEvent.setup();
      renderWithClient(<LeadsPageClient />);

      await user.click(await screen.findByRole("checkbox", { name: "Select a@x.test" }));
      await user.click(screen.getByRole("checkbox", { name: "Select c@x.test" }));
      await user.click(screen.getByRole("button", { name: "Create list from selected" }));

      const dialog = await screen.findByRole("dialog");
      expect(within(dialog).getByText("1 lead will be added to the new list.")).toBeInTheDocument();
      await user.type(within(dialog).getByLabelText(/list name/i), "Prospects");
      await user.click(within(dialog).getByRole("button", { name: "Create list" }));

      await waitFor(() => expect(createLeadList).toHaveBeenCalledWith("ws-1", "Prospects"));
      await waitFor(() =>
        expect(addLeadListMember).toHaveBeenCalledWith("ws-1", "new-list", "l1"),
      );
      expect(addLeadListMember).toHaveBeenCalledTimes(1);
      await waitFor(() => expect(push).toHaveBeenCalledWith("/app/leads/lists/new-list"));
    });

    it("keeps the Archived badge on the name's line for long, short and missing names", async () => {
      mockWorkspace("MEMBER");
      listLeadLists.mockResolvedValue({ items: [], next_cursor: null });
      const longName = "Bartholomew-Maximilian ".repeat(6).trim();
      listLeads.mockResolvedValue({
        items: [
          { ...lead("l1", "a@x.test", true), first_name: longName },
          { ...lead("l2", "b@x.test", true), first_name: "Bo" },
          { ...lead("l3", "c@x.test", true), first_name: null },
        ],
        next_cursor: null,
      });
      renderWithClient(<LeadsPageClient />);

      await screen.findByTitle(longName);
      const cells = screen.getAllByTestId("lead-name-cell");
      expect(cells).toHaveLength(3);
      for (const [cell, name] of [
        [cells[0], longName],
        [cells[1], "Bo"],
        [cells[2], "Unnamed lead"],
      ] as const) {
        expect(cell).toHaveClass("flex");
        expect(cell).not.toHaveClass("flex-wrap");
        const nameEl = within(cell).getByTitle(name);
        expect(nameEl).toHaveClass("truncate");
        expect(nameEl).toHaveTextContent(name);
        const badge = within(cell).getByText("Archived");
        expect(badge.parentElement).toBe(cell);
        expect(badge).toHaveClass("shrink-0", "whitespace-nowrap");
      }
    });

    it("restores selected archived leads and labels erased ones", async () => {
      mockWorkspace("MANAGER");
      listLeadLists.mockResolvedValue({ items: [], next_cursor: null });
      listLeads.mockResolvedValue({
        items: [lead("l1", "a@x.test", true), lead("l2", "erased-1@erased.invalid", true, true)],
        next_cursor: null,
      });
      bulkUnarchiveLeads.mockResolvedValue({ results: [], succeeded: 1, failed: 0 });
      const user = userEvent.setup();
      renderWithClient(<LeadsPageClient />);

      expect(await screen.findByText("Erased lead")).toBeInTheDocument();
      await user.click(screen.getByRole("checkbox", { name: "Select a@x.test" }));
      await user.click(screen.getByRole("button", { name: "Restore selected" }));
      await waitFor(() =>
        expect(bulkUnarchiveLeads).toHaveBeenCalledWith("ws-1", [
          { id: "l1", expected_version: 5 },
        ]),
      );
    });

    it("deletes the selected leads after a count, a warning and typing DELETE", async () => {
      mockWorkspace("ADMIN");
      listLeadLists.mockResolvedValue({ items: [], next_cursor: null });
      listLeads.mockResolvedValue({
        items: [
          lead("l1", "a@x.test", true),
          lead("l3", "erased-1@erased.invalid", true, true),
          lead("l4", "d@x.test"),
        ],
        next_cursor: null,
      });
      bulkDeleteLeads
        .mockResolvedValueOnce({
          dry_run: true, matched: 2, in_active_campaigns: 1, deleted: 0, skipped: 0, skipped_reasons: {},
        })
        .mockResolvedValueOnce({
          dry_run: false, matched: 2, in_active_campaigns: 1, deleted: 1, skipped: 1,
          skipped_reasons: { send_in_flight: 1 },
        });
      const user = userEvent.setup();
      renderWithClient(<LeadsPageClient />);

      await user.click(await screen.findByRole("checkbox", { name: "Select all leads on this page" }));
      await user.click(screen.getByRole("button", { name: "Delete selected" }));
      // Erased leads are left out; active and archived ones are both deleted.
      expect(bulkDeleteLeads).toHaveBeenCalledWith("ws-1", { ids: ["l1", "l4"] }, { dryRun: true });
      const dialog = await screen.findByRole("dialog");
      expect(within(dialog).getByText("Delete 2 leads permanently?")).toBeInTheDocument();
      expect(
        within(dialog).getByText(/1 lead is in active campaigns; their unsent emails will be cancelled/),
      ).toBeInTheDocument();
      const confirm = within(dialog).getByRole("button", { name: "Delete permanently" });
      expect(confirm).toBeDisabled();
      await user.type(within(dialog).getByRole("textbox"), "DELETE");
      await user.click(confirm);

      await waitFor(() =>
        expect(bulkDeleteLeads).toHaveBeenLastCalledWith(
          "ws-1",
          { ids: ["l1", "l4"] },
          { confirm: "DELETE", expectedCount: 2 },
        ),
      );
      await waitFor(() =>
        expect(listLeads).toHaveBeenCalledTimes(2), // the list refreshes
      );
    });

    it("counts again and explains when the number of matching leads changed", async () => {
      mockWorkspace("ADMIN");
      listLeadLists.mockResolvedValue({ items: [], next_cursor: null });
      listLeads.mockResolvedValue({
        items: [lead("l1", "a@x.test"), lead("l4", "d@x.test")],
        next_cursor: null,
      });
      const changed = "The number of matching leads changed, review again";
      bulkDeleteLeads
        .mockResolvedValueOnce({
          dry_run: true, matched: 2, in_active_campaigns: 0, deleted: 0, skipped: 0, skipped_reasons: {},
        })
        .mockRejectedValueOnce(new ApiError(changed, 409, "count_changed", "req-1"))
        .mockResolvedValueOnce({
          dry_run: true, matched: 3, in_active_campaigns: 0, deleted: 0, skipped: 0, skipped_reasons: {},
        });
      const user = userEvent.setup();
      renderWithClient(<LeadsPageClient />);

      await user.click(await screen.findByRole("checkbox", { name: "Select all leads on this page" }));
      await user.click(screen.getByRole("button", { name: "Delete selected" }));
      const dialog = await screen.findByRole("dialog");
      await user.type(within(dialog).getByRole("textbox"), "DELETE");
      await user.click(within(dialog).getByRole("button", { name: "Delete permanently" }));

      expect(await within(dialog).findByText(changed)).toBeInTheDocument();
      expect(within(dialog).getByText("Delete 3 leads permanently?")).toBeInTheDocument();
      expect(bulkDeleteLeads).toHaveBeenLastCalledWith("ws-1", { ids: ["l1", "l4"] }, { dryRun: true });
    });

    it("selects every lead matching the filter and deletes by filter", async () => {
      mockWorkspace("OWNER");
      nav.search = "q=acme&status=ALL";
      listLeadLists.mockResolvedValue({ items: [], next_cursor: null });
      listLeads.mockResolvedValue({
        items: [lead("l1", "a@x.test"), lead("l2", "b@x.test")],
        next_cursor: "next",
        total: 120,
      });
      bulkDeleteLeads.mockResolvedValue({
        dry_run: true, matched: 120, in_active_campaigns: 0, deleted: 0, skipped: 0, skipped_reasons: {},
      });
      const user = userEvent.setup();
      renderWithClient(<LeadsPageClient />);

      await user.click(await screen.findByRole("checkbox", { name: "Select all leads on this page" }));
      await user.click(screen.getByRole("button", { name: "Select all leads matching this filter" }));
      const filter = { filter: { q: "acme", status: "ALL", list_id: null } };
      await waitFor(() =>
        expect(bulkDeleteLeads).toHaveBeenCalledWith("ws-1", filter, { dryRun: true }),
      );
      expect(await screen.findByText("120 selected")).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Archive selected" })).not.toBeInTheDocument();
      await user.click(screen.getByRole("button", { name: "Delete selected" }));
      expect(await screen.findByText("Delete 120 leads permanently?")).toBeInTheDocument();
      // Above 50 leads the word is not enough: the count must be typed.
      const dialog = screen.getByRole("dialog");
      const confirm = within(dialog).getByRole("button", { name: "Delete permanently" });
      const input = within(dialog).getByRole("textbox");
      await user.type(input, "DELETE");
      expect(confirm).toBeDisabled();
      await user.clear(input);
      await user.type(input, "120");
      expect(confirm).toBeEnabled();
      await user.click(confirm);
      await waitFor(() =>
        expect(bulkDeleteLeads).toHaveBeenCalledWith("ws-1", filter, {
          confirm: "120",
          expectedCount: 120,
        }),
      );
      await waitFor(() => expect(screen.queryByText("120 selected")).not.toBeInTheDocument());
    });

    it("offers no permanent delete to a manager", async () => {
      mockWorkspace("MANAGER");
      listLeadLists.mockResolvedValue({ items: [], next_cursor: null });
      listLeads.mockResolvedValue({ items: [lead("l1", "a@x.test", true)], next_cursor: null });
      const user = userEvent.setup();
      renderWithClient(<LeadsPageClient />);
      await user.click(await screen.findByRole("checkbox", { name: "Select a@x.test" }));
      expect(screen.getByRole("button", { name: "Restore selected" })).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Delete selected" })).not.toBeInTheDocument();
    });

    it("shows no selection controls to a read-only role", async () => {
      mockWorkspace("VIEWER");
      listLeadLists.mockResolvedValue({ items: [], next_cursor: null });
      listLeads.mockResolvedValue({ items: [lead("l1", "a@x.test")], next_cursor: null });
      renderWithClient(<LeadsPageClient />);
      await screen.findByText("a@x.test");
      expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
    });

    async function openRowMenu(email: string) {
      await userEvent.click(await screen.findByRole("button", { name: `Actions for ${email}` }));
      return screen.getByRole("menu");
    }

    it("row menu offers View and Edit to a member; Edit opens the prefilled dialog", async () => {
      mockWorkspace("MEMBER");
      listLeadLists.mockResolvedValue({ items: [], next_cursor: null });
      listLeads.mockResolvedValue({ items: [lead("l1", "a@x.test")], next_cursor: null });
      updateLead.mockResolvedValue(lead("l1", "a@x.test"));
      renderWithClient(<LeadsPageClient />);

      const menu = await openRowMenu("a@x.test");
      expect(within(menu).getByRole("menuitem", { name: "View" })).toHaveAttribute(
        "href",
        "/app/leads/l1",
      );
      await userEvent.click(within(menu).getByRole("menuitem", { name: "Edit" }));

      const dialog = await screen.findByRole("dialog");
      expect(within(dialog).getByLabelText(/Email/)).toHaveValue("a@x.test");
      expect(within(dialog).getByLabelText("First name")).toHaveValue("Ada");
      await userEvent.click(within(dialog).getByRole("button", { name: "Save changes" }));
      await waitFor(() =>
        expect(updateLead).toHaveBeenCalledWith(
          "ws-1",
          "l1",
          expect.objectContaining({ expected_version: 5 }),
        ),
      );
    });

    it("row menu has no Edit for a viewer", async () => {
      mockWorkspace("VIEWER");
      listLeadLists.mockResolvedValue({ items: [], next_cursor: null });
      listLeads.mockResolvedValue({ items: [lead("l1", "a@x.test")], next_cursor: null });
      renderWithClient(<LeadsPageClient />);

      const menu = await openRowMenu("a@x.test");
      expect(within(menu).getByRole("menuitem", { name: "View" })).toBeInTheDocument();
      expect(within(menu).queryByRole("menuitem", { name: "Edit" })).not.toBeInTheDocument();
    });

    it("row menu has no Edit for an erased lead", async () => {
      mockWorkspace("OWNER");
      listLeadLists.mockResolvedValue({ items: [], next_cursor: null });
      listLeads.mockResolvedValue({
        items: [lead("l1", "erased-l1@erased.invalid", true, true)],
        next_cursor: null,
      });
      renderWithClient(<LeadsPageClient />);

      const menu = await openRowMenu("erased-l1@erased.invalid");
      expect(within(menu).queryByRole("menuitem", { name: "Edit" })).not.toBeInTheDocument();
    });
  });

  describe("pages", () => {
    function mockPage(count: number, total: number) {
      mockWorkspace("MEMBER");
      listLeadLists.mockResolvedValue({ items: [], next_cursor: null });
      listLeads.mockResolvedValue({
        items: Array.from({ length: count }, (_, i) => ({
          id: `l${i}`, email: `l${i}@x.test`, first_name: "Ada", last_name: null,
          company: null, title: null, ...emptyProfile, list_count: 0,
          created_at: "2026-01-01T00:00:00Z",
        })),
        next_cursor: null,
        total,
      });
    }

    it("shows the range and total and moves between pages, keeping filters", async () => {
      nav.search = "q=acme&page=3&size=50";
      mockPage(50, 480);
      const user = userEvent.setup();
      renderWithClient(<LeadsPageClient />);

      expect(await screen.findByText("101–150 of 480")).toBeInTheDocument();
      expect(listLeads).toHaveBeenCalledWith("ws-1", expect.objectContaining({ page: 3, limit: 50 }));
      expect(screen.getByRole("button", { name: "Page 3" })).toHaveAttribute("aria-current", "page");
      await user.click(screen.getByRole("button", { name: "Next" }));
      expect(push).toHaveBeenLastCalledWith("/app/leads?q=acme&page=4&size=50");
      await user.click(screen.getByRole("button", { name: "Page 10" }));
      expect(push).toHaveBeenLastCalledWith("/app/leads?q=acme&page=10&size=50");
      await user.click(screen.getByRole("button", { name: "Page 1" }));
      expect(push).toHaveBeenLastCalledWith("/app/leads?q=acme&size=50");
      // Another size, sort or filter starts at the first page again.
      await user.selectOptions(screen.getByLabelText("Rows per page"), "100");
      expect(push).toHaveBeenLastCalledWith("/app/leads?q=acme&size=100");
      await user.click(screen.getByRole("button", { name: /^Email/ }));
      expect(push).toHaveBeenLastCalledWith("/app/leads?q=acme&size=50&sort=email_asc");
    });

    it("goes to the last page when the requested one no longer exists", async () => {
      nav.search = "page=9";
      mockPage(0, 30);
      renderWithClient(<LeadsPageClient />);
      await waitFor(() => expect(replace).toHaveBeenCalledWith("/app/leads?page=2"));
      expect(screen.queryByText("No leads yet")).not.toBeInTheDocument();
    });

    it("puts the row menu next to the checkbox, not at the far right", async () => {
      mockPage(1, 1);
      renderWithClient(<LeadsPageClient />);
      const cells = within((await screen.findByText("l0@x.test")).closest("tr")!).getAllByRole("cell");
      expect(within(cells[1]).getByRole("button", { name: "Actions for l0@x.test" })).toBeInTheDocument();
    });
  });

  describe("column sorting", () => {
    function mockOneLead() {
      mockWorkspace("VIEWER");
      listLeadLists.mockResolvedValue({ items: [], next_cursor: null });
      listLeads.mockResolvedValue({
        items: [
          {
            id: "lead-1",
            email: "ada@example.com",
            first_name: "Ada",
            last_name: null,
            company: null,
            title: null,
            ...emptyProfile,
            list_count: 0,
            created_at: "2026-01-01T00:00:00Z",
          },
        ],
        next_cursor: "next-page",
      });
    }

    const header = (name: string) => screen.getByRole("columnheader", { name: new RegExp(name) });

    it("defaults to newest first and marks only the date column", async () => {
      mockOneLead();
      renderWithClient(<LeadsPageClient />);

      await screen.findByText("ada@example.com");
      expect(listLeads).toHaveBeenCalledWith("ws-1", expect.objectContaining({ sort: "created_desc" }));
      expect(header("Created")).toHaveAttribute("aria-sort", "descending");
      expect(header("Created")).toHaveTextContent("▼");
      for (const name of ["Lead", "Email", "Company"]) {
        expect(header(name)).toHaveAttribute("aria-sort", "none");
      }
      expect(screen.queryByRole("columnheader", { name: /Job title/ })).not.toHaveAttribute("aria-sort");
    });

    it("clicking a header puts the sort in the URL, back on the first page", async () => {
      mockOneLead();
      const user = userEvent.setup();
      renderWithClient(<LeadsPageClient />);

      await user.click(await screen.findByRole("button", { name: /Email/ }));
      expect(push).toHaveBeenLastCalledWith("/app/leads?sort=email_asc");
      await user.click(screen.getByRole("button", { name: /Created/ }));
      expect(push).toHaveBeenLastCalledWith("/app/leads?sort=created_asc");
    });

    it("reads the sort from the URL, toggles it and returns to page 1", async () => {
      nav.search = "status=ARCHIVED&sort=company_asc&page=1";
      mockOneLead();
      const user = userEvent.setup();
      renderWithClient(<LeadsPageClient />);

      await screen.findByText("ada@example.com");
      expect(listLeads).toHaveBeenCalledWith(
        "ws-1",
        expect.objectContaining({ sort: "company_asc", page: 1, status: "ARCHIVED" }),
      );
      expect(header("Company")).toHaveAttribute("aria-sort", "ascending");
      expect(header("Company")).toHaveTextContent("▲");
      expect(header("Created")).toHaveAttribute("aria-sort", "none");

      await user.click(screen.getByRole("button", { name: /Company/ }));
      expect(push).toHaveBeenLastCalledWith("/app/leads?status=ARCHIVED&sort=company_desc");
      // Back to the default: it leaves the URL.
      await user.click(screen.getByRole("button", { name: /Created/ }));
      expect(push).toHaveBeenLastCalledWith("/app/leads?status=ARCHIVED");
    });

    it("ignores an unknown sort in the URL", async () => {
      nav.search = "sort=bogus";
      mockOneLead();
      renderWithClient(<LeadsPageClient />);

      await screen.findByText("ada@example.com");
      expect(listLeads).toHaveBeenCalledWith("ws-1", expect.objectContaining({ sort: "created_desc" }));
    });
  });
});
