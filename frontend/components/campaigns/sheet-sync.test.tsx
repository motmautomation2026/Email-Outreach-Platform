import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

const api = vi.hoisted(() => ({
  getSheetSync: vi.fn(),
  listSheetSyncCustomFields: vi.fn(),
  previewSheetSync: vi.fn(),
  saveSheetSync: vi.fn(),
  syncSheetNow: vi.fn(),
  stopSheetSync: vi.fn(),
}));
vi.mock("@/lib/sheet-sync-api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/sheet-sync-api")>()),
  ...api,
}));

const { useWorkspace } = vi.hoisted(() => ({ useWorkspace: vi.fn() }));
vi.mock("@/lib/workspace-context", () => ({ useWorkspace }));

const toast = vi.hoisted(() => vi.fn());
vi.mock("@/components/ui/toast", () => ({ useToast: () => ({ toast }) }));

import { ApiError } from "@/lib/api-client";
import {
  type SheetSyncConfig,
  type SheetSyncState,
  parseSpreadsheetId,
  sheetSyncErrorText,
} from "@/lib/sheet-sync-api";

import { SheetSyncButton } from "./sheet-sync-button";
import { SheetSyncCard } from "./sheet-sync-card";

const SA = "outly-sync@proj.iam.gserviceaccount.com";
const SHEET_ID = "1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789";

function state(sync: Partial<SheetSyncConfig> | null, configured = true): SheetSyncState {
  return {
    configured,
    service_account_email: configured ? SA : null,
    sync: sync && {
      id: "s-1",
      campaign_id: "camp-1",
      spreadsheet_id: SHEET_ID,
      tab_name: "Email_Data",
      column_mapping: { EMAIL: "email", "DEAL OWNER": "team" },
      campaign_column_header: "OUTLY CAMPAIGN",
      status: "ACTIVE",
      last_synced_at: "2026-12-19T10:00:00Z",
      next_sync_at: null,
      last_error_code: null,
      last_error_message: null,
      last_row_count: 42,
      syncing: false,
      version: 1,
      ...sync,
    },
    recent_runs: [],
    field_catalogue: [
      { id: "email", header: "EMAIL" },
      { id: "first_name", header: "FIRST NAME" },
      { id: "status", header: "STATUS" },
    ],
    team_owned_defaults: ["DEAL OWNER"],
  };
}

function renderWith(ui: React.ReactElement, role = "MEMBER") {
  useWorkspace.mockReturnValue({ activeWorkspaceId: "ws-1", activeWorkspace: { role_code: role } });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={client}>{ui}</QueryClientProvider>);
}

const campaign = (status: string) => ({ id: "camp-1", status });

afterEach(() => vi.clearAllMocks());

describe("helpers", () => {
  it("takes the ID out of a full sheet URL and rejects junk", () => {
    expect(parseSpreadsheetId(`https://docs.google.com/spreadsheets/d/${SHEET_ID}/edit#gid=0`)).toBe(
      SHEET_ID,
    );
    expect(parseSpreadsheetId(` ${SHEET_ID} `)).toBe(SHEET_ID);
    expect(parseSpreadsheetId("not a sheet")).toBeNull();
  });

  it("gives a friendly sentence for each known error", () => {
    expect(sheetSyncErrorText("sheet_not_shared", "x", SA)).toBe(
      `Share the sheet with ${SA} as Editor.`,
    );
    expect(sheetSyncErrorText("tab_missing", "x", SA, "Email_Data")).toContain('"Email_Data"');
    expect(sheetSyncErrorText("sheet_not_found", "x", SA)).toMatch(/couldn't find that sheet/);
    expect(sheetSyncErrorText("sheets_not_configured", "x", null)).toBe(
      "Google Sheets sync isn't set up yet. Contact your admin.",
    );
    expect(sheetSyncErrorText("other", "Server said so", SA)).toBe("Server said so");
  });
});

describe("SheetSyncButton", () => {
  it.each([
    ["MEMBER", "RUNNING", true],
    ["MEMBER", "PAUSED", true],
    ["MANAGER", "COMPLETED", true],
    ["VIEWER", "RUNNING", false],
    ["OWNER", "DRAFT", false],
    ["OWNER", "SCHEDULED", false],
    ["OWNER", "ARCHIVED", false],
  ])("%s on a %s campaign: shown=%s", (role, status, shown) => {
    api.getSheetSync.mockResolvedValue(state(null));
    renderWith(<SheetSyncButton campaign={campaign(status)} />, role);
    const button = screen.queryByRole("button", { name: "Sync to Google Sheet" });
    expect(Boolean(button)).toBe(shown);
  });
});

describe("SheetSyncDialog (from the button)", () => {
  async function openDialog(s = state(null)) {
    api.getSheetSync.mockResolvedValue(s);
    const user = userEvent.setup();
    renderWith(<SheetSyncButton campaign={campaign("RUNNING")} />);
    await waitFor(() => expect(api.getSheetSync).toHaveBeenCalled());
    await user.click(screen.getByRole("button", { name: "Sync to Google Sheet" }));
    return user;
  }

  it("shows the share hint with a copy button and sends the ID from a pasted URL", async () => {
    api.previewSheetSync.mockResolvedValue({
      spreadsheet_id: SHEET_ID,
      tab_name: "Email_Data",
      headers: [],
      suggested_mapping: {},
      unmapped: [],
      email_column_found: false,
      campaign_column_header: "OUTLY CAMPAIGN",
      campaign_column_exists: false,
    });
    const user = await openDialog();
    // userEvent.setup() installs its own clipboard stub.
    const writeText = vi.spyOn(navigator.clipboard, "writeText");

    await screen.findByText(SA);
    await user.click(screen.getByRole("button", { name: "Copy email" }));
    expect(writeText).toHaveBeenCalledWith(SA);
    expect(screen.getByText("Copied")).toBeInTheDocument();

    expect(screen.getByLabelText(/Tab name/)).toHaveValue("Email_Data");
    const link = screen.getByLabelText(/Google Sheet link or ID/);
    await user.type(link, "junk");
    expect(screen.getByRole("button", { name: "Check" })).toBeDisabled();
    await user.clear(link);
    await user.type(link, `https://docs.google.com/spreadsheets/d/${SHEET_ID}/edit`);
    await user.click(screen.getByRole("button", { name: "Check" }));
    // The backend parses the URL too; the client checked it is parseable.
    await waitFor(() => expect(api.previewSheetSync).toHaveBeenCalled());
    expect(api.previewSheetSync.mock.calls[0][2].tab_name).toBe("Email_Data");
  });

  it("maps columns: ✓ for auto-matches, a dropdown for the rest, EMAIL required", async () => {
    api.listSheetSyncCustomFields.mockResolvedValue(["company_size"]);
    api.previewSheetSync.mockResolvedValue({
      spreadsheet_id: SHEET_ID,
      tab_name: "Email_Data",
      headers: [
        { header: "E-MAIL", column: "A", suggestion: null },
        { header: "FIRST NAME", column: "B", suggestion: "first_name" },
        { header: "DEAL OWNER", column: "C", suggestion: "team" },
        { header: "SIZE", column: "D", suggestion: null },
      ],
      suggested_mapping: { "E-MAIL": null, "FIRST NAME": "first_name", "DEAL OWNER": "team", SIZE: null },
      unmapped: ["E-MAIL", "SIZE"],
      email_column_found: false,
      campaign_column_header: "OUTLY CAMPAIGN",
      campaign_column_exists: false,
    });
    api.saveSheetSync.mockResolvedValue(state({}));
    const user = await openDialog();

    await user.type(screen.getByLabelText(/Google Sheet link or ID/), SHEET_ID);
    await user.click(screen.getByRole("button", { name: "Check" }));

    await screen.findByText(/Step 2/);
    expect(screen.getAllByLabelText("Matched automatically")).toHaveLength(1);
    expect(screen.getByLabelText("Outly field for DEAL OWNER")).toHaveValue("team");
    expect(screen.getByLabelText("Outly field for SIZE")).toHaveValue("");
    expect(screen.getByText(/adds an OUTLY CAMPAIGN column/)).toBeInTheDocument();
    expect(screen.getByText(/never deletes rows/)).toBeInTheDocument();

    expect(screen.getByText("Map one column to EMAIL to continue.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Start sync" })).toBeDisabled();

    await screen.findAllByRole("option", { name: "Custom field: company_size" });
    await user.selectOptions(screen.getByLabelText("Outly field for SIZE"), "custom:company_size");
    await user.selectOptions(screen.getByLabelText("Outly field for E-MAIL"), "email");
    await user.click(screen.getByRole("button", { name: "Start sync" }));

    await waitFor(() => expect(toast).toHaveBeenCalledWith("Sheet sync started"));
    expect(api.saveSheetSync.mock.calls[0][2]).toEqual({
      spreadsheet: SHEET_ID,
      tab_name: "Email_Data",
      column_mapping: {
        "E-MAIL": "email",
        "FIRST NAME": "first_name",
        "DEAL OWNER": "team",
        SIZE: "custom:company_size",
      },
    });
  });

  it.each([
    ["sheet_not_shared", `Share the sheet with ${SA} as Editor.`],
    ["tab_missing", 'We couldn\'t find a tab named "Email_Data" in this sheet.'],
    ["sheet_not_found", "We couldn't find that sheet. Check the link, or whether it was deleted."],
  ])("shows a friendly message for %s", async (code, text) => {
    api.previewSheetSync.mockRejectedValue(new ApiError("raw", 422, code, "req-1"));
    const user = await openDialog();
    await user.type(screen.getByLabelText(/Google Sheet link or ID/), SHEET_ID);
    await user.click(screen.getByRole("button", { name: "Check" }));
    expect(await screen.findByText(text)).toBeInTheDocument();
  });

  it("says the feature isn't set up when the server has no key", async () => {
    await openDialog(state(null, false));
    expect(
      await screen.findByText("Google Sheets sync isn't set up yet. Contact your admin."),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Check" })).not.toBeInTheDocument();
  });
});

describe("SheetSyncCard", () => {
  it("shows an active sync with its rows, and Sync now / Edit mapping / Stop", async () => {
    api.getSheetSync.mockResolvedValue(state({}));
    api.syncSheetNow.mockResolvedValue(state({ syncing: true }));
    const user = userEvent.setup();
    renderWith(<SheetSyncCard campaign={campaign("RUNNING")} />);

    expect(await screen.findByText("Syncing every 15 minutes")).toBeInTheDocument();
    expect(screen.getByText("42")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Edit mapping" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Stop" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Sync now" }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Sync started"));
    expect(await screen.findByText("Syncing now…")).toBeInTheDocument();
  });

  it("shows the friendly error of a failed sync", async () => {
    api.getSheetSync.mockResolvedValue(
      state({ status: "ERROR", last_error_code: "sheet_not_shared", last_error_message: "raw" }),
    );
    renderWith(<SheetSyncCard campaign={campaign("PAUSED")} />);
    expect(await screen.findByText(`Share the sheet with ${SA} as Editor.`)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Sync now" })).toBeInTheDocument();
  });

  it("asks for a new mapping without offering Sync now", async () => {
    api.getSheetSync.mockResolvedValue(
      state({
        status: "NEEDS_MAPPING",
        last_error_code: "mapping_headers_missing",
        last_error_message: "Column FIRST NAME is gone from the sheet.",
      }),
    );
    renderWith(<SheetSyncCard campaign={campaign("COMPLETED")} />);
    expect(await screen.findByText("Needs a new column mapping")).toBeInTheDocument();
    expect(screen.getByText("Column FIRST NAME is gone from the sheet.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Sync now" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Edit mapping" })).toBeInTheDocument();
  });

  it("resumes a stopped sync by re-saving the same sheet and mapping", async () => {
    const stopped = state({ status: "STOPPED" });
    api.getSheetSync.mockResolvedValue(stopped);
    api.saveSheetSync.mockResolvedValue(state({}));
    const user = userEvent.setup();
    renderWith(<SheetSyncCard campaign={campaign("PAUSED")} />);

    expect(await screen.findByText("Sync stopped")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Stop" })).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Resume" }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Sheet sync resumed"));
    expect(api.saveSheetSync.mock.calls[0][2]).toEqual({
      spreadsheet: SHEET_ID,
      tab_name: "Email_Data",
      column_mapping: stopped.sync?.column_mapping,
    });
  });

  it("shows a refused Resume's reason", async () => {
    api.getSheetSync.mockResolvedValue(state({ status: "STOPPED" }));
    api.saveSheetSync.mockRejectedValue(new ApiError("raw", 422, "tab_missing", "req-1"));
    const user = userEvent.setup();
    renderWith(<SheetSyncCard campaign={campaign("RUNNING")} />);
    await user.click(await screen.findByRole("button", { name: "Resume" }));
    expect(
      await screen.findByText('We couldn\'t find a tab named "Email_Data" in this sheet.'),
    ).toBeInTheDocument();
  });

  it("is read-only for a VIEWER", async () => {
    api.getSheetSync.mockResolvedValue(state({}));
    renderWith(<SheetSyncCard campaign={campaign("RUNNING")} />, "VIEWER");
    expect(await screen.findByText("Syncing every 15 minutes")).toBeInTheDocument();
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
  });

  it("archived campaign: shows the stopped sync without actions", async () => {
    api.getSheetSync.mockResolvedValue(state({ status: "STOPPED" }));
    renderWith(<SheetSyncCard campaign={campaign("ARCHIVED")} />, "OWNER");
    expect(await screen.findByText("Sync stopped")).toBeInTheDocument();
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
  });

  it("is hidden for a draft campaign", () => {
    renderWith(<SheetSyncCard campaign={campaign("DRAFT")} />, "OWNER");
    expect(screen.queryByText("Google Sheet")).not.toBeInTheDocument();
    expect(api.getSheetSync).not.toHaveBeenCalled();
  });

  it("says the feature isn't set up when the server has no key", async () => {
    api.getSheetSync.mockResolvedValue(state(null, false));
    renderWith(<SheetSyncCard campaign={campaign("RUNNING")} />);
    expect(
      await screen.findByText("Google Sheets sync isn't set up yet. Contact your admin."),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Set up sync" })).not.toBeInTheDocument();
  });
});
