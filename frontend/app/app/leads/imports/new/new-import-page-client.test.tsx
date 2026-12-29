import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

const { push } = vi.hoisted(() => ({ push: vi.fn() }));

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push, replace: vi.fn() }),
}));

const { createImport, previewImport, uploadImportFile } = vi.hoisted(() => ({
  createImport: vi.fn(),
  previewImport: vi.fn(),
  uploadImportFile: vi.fn(),
}));

vi.mock("@/lib/imports-api", () => ({ createImport, previewImport, uploadImportFile }));

const { listLeadLists } = vi.hoisted(() => ({ listLeadLists: vi.fn() }));

vi.mock("@/lib/leads-api", () => ({ listLeadLists }));

const { useWorkspace } = vi.hoisted(() => ({ useWorkspace: vi.fn() }));

vi.mock("@/lib/workspace-context", () => ({ useWorkspace }));

import { NewImportPageClient } from "./new-import-page-client";

const HEADERS = ["Email Address", "First Name", "Phone Number", "Company Website", "Notes"];

function renderPage() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <NewImportPageClient />
    </QueryClientProvider>,
  );
}

async function uploadCsv(user: ReturnType<typeof userEvent.setup>) {
  await user.upload(
    screen.getByLabelText(/upload a file/i),
    new File(["x"], "leads.csv", { type: "text/csv" }),
  );
  await user.click(screen.getByRole("button", { name: /upload & next/i }));
  await screen.findByText("Map Columns");
}

describe("NewImportPageClient", () => {
  afterEach(() => {
    vi.clearAllMocks();
  });

  function arrange() {
    useWorkspace.mockReturnValue({ activeWorkspaceId: "ws-1" });
    listLeadLists.mockResolvedValue({ items: [], next_cursor: null });
    uploadImportFile.mockResolvedValue({
      storage_object_key: "workspace/ws-1/imports/a.csv",
      storage_object_version: "v1",
      storage_object_digest: "d".repeat(64),
      headers: HEADERS,
      sample_rows: [],
      detected_total_rows: 3,
      warnings: [],
      blank_lines_skipped: 1,
    });
    // QA's file: an imported row, a repeat of it, and a bad address, plus a blank line.
    previewImport.mockResolvedValue({
      total_rows: 3,
      blank_lines_skipped: 1,
      summary: [
        { status: "REJECTED", reason: "invalid_email", count: 1 },
        { status: "READY", reason: "phone_invalid_left_blank", count: 1 },
        { status: "DUPLICATE", reason: "duplicate_in_file", count: 1 },
      ],
      rows: [
        { row_number: 1, email: "ada@example.com", status: "READY", reason: "phone_invalid_left_blank" },
        { row_number: 2, email: "ADA@example.com", status: "DUPLICATE", reason: "duplicate_in_file" },
        { row_number: 3, email: "not-an-email", status: "REJECTED", reason: "invalid_email" },
      ],
    });
    createImport.mockResolvedValue({ id: "import-1" });
  }

  it("refuses a file that is not a CSV before uploading it", async () => {
    arrange();
    const user = userEvent.setup({ applyAccept: false }); // "All files" in the picker
    renderPage();
    const input = screen.getByLabelText(/upload a file/i);
    await user.upload(input, new File(["x"], "leads.xlsx"));
    expect(screen.getByText(/only CSV files \(\.csv\) are supported/i)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /upload & next/i })).toBeDisabled();
    await user.upload(input, new File(["x"], "LEADS.CSV"));
    expect(screen.queryByText(/only CSV files/i)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: /upload & next/i })).toBeEnabled();
    expect(uploadImportFile).not.toHaveBeenCalled();
  });

  it("auto-maps headers, offers every lead field, and sends the mapping as field -> header", async () => {
    arrange();
    const user = userEvent.setup();
    renderPage();
    await uploadCsv(user);

    const selects = screen.getAllByRole("combobox");
    expect(selects).toHaveLength(HEADERS.length);
    expect(selects.map((select) => (select as HTMLSelectElement).value)).toEqual([
      "email",
      "first_name",
      "phone",
      "company_website",
      "",
    ]);
    const optionLabels = within(selects[0]).getAllByRole("option").map((o) => o.textContent);
    expect(optionLabels).toEqual(
      expect.arrayContaining(["Email", "Job title", "Phone", "Company founded year"]),
    );

    await user.selectOptions(selects[4], "department");
    await user.click(screen.getByRole("button", { name: /continue to confirm/i }));
    await user.click(await screen.findByRole("button", { name: /start import/i }));

    await waitFor(() =>
      expect(createImport).toHaveBeenCalledWith("ws-1", {
        storage_object_key: "workspace/ws-1/imports/a.csv",
        storage_object_version: "v1",
        storage_object_digest: "d".repeat(64),
        import_kind: "LEADS",
        mapping: {
          // The API contract is field -> CSV header.
          columns: {
            email: "Email Address",
            first_name: "First Name",
            phone: "Phone Number",
            company_website: "Company Website",
            department: "Notes",
          },
          source_filename: "leads.csv",
        },
        list_id: null,
        existing_leads: "fill",
      }),
    );
    expect(push).toHaveBeenCalledWith("/app/leads/imports/import-1");
  });

  it("creates the target list when the import starts, once, and hides the list picker", async () => {
    arrange();
    const createTargetList = vi.fn().mockResolvedValue("new-list-1");
    createImport.mockRejectedValueOnce(new Error("boom")).mockResolvedValue({ id: "import-1" });
    const user = userEvent.setup();
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    render(
      <QueryClientProvider client={client}>
        <NewImportPageClient createTargetList={createTargetList} onImported={vi.fn()} />
      </QueryClientProvider>,
    );

    expect(screen.queryByLabelText(/add to list/i)).not.toBeInTheDocument();
    expect(screen.queryByText("Suppressions")).not.toBeInTheDocument();
    await uploadCsv(user);
    expect(createTargetList).not.toHaveBeenCalled(); // cancelling here leaves nothing behind

    await user.click(screen.getByRole("button", { name: /continue to confirm/i }));
    await user.click(await screen.findByRole("button", { name: /start import/i }));
    await waitFor(() => expect(createImport).toHaveBeenCalledTimes(1));
    // A failed start is retried without creating a second list.
    await user.click(await screen.findByRole("button", { name: /start import/i }));
    await waitFor(() => expect(createImport).toHaveBeenCalledTimes(2));

    expect(createTargetList).toHaveBeenCalledTimes(1);
    expect(createImport).toHaveBeenLastCalledWith(
      "ws-1",
      expect.objectContaining({ import_kind: "LEADS", list_id: "new-list-1" }),
    );
  });

  it("previews every row with a status, a reason and counts that add up", async () => {
    arrange();
    const user = userEvent.setup();
    renderPage();
    await uploadCsv(user);
    await user.click(screen.getByRole("button", { name: /continue to confirm/i }));
    await screen.findByText("Confirm Import");

    expect(previewImport).toHaveBeenCalledWith(
      "ws-1",
      expect.objectContaining({ import_kind: "LEADS", list_id: null }),
    );
    expect(screen.getByTestId("import-preview-summary")).toHaveTextContent(
      "3 rows: 1 ready, 1 duplicate in file, 1 invalid email · 1 blank line skipped",
    );
    const rows = within(screen.getAllByRole("table")[0]).getAllByRole("row").slice(1);
    expect(rows).toHaveLength(3);
    expect(rows[0]).toHaveTextContent("ada@example.com");
    expect(rows[0]).toHaveTextContent("Ready");
    expect(rows[0]).toHaveTextContent("phone number not valid, left blank");
    expect(rows[1]).toHaveTextContent("Duplicate in file");
    expect(rows[1]).toHaveTextContent(/same email as an earlier row/i);
    expect(rows[2]).toHaveTextContent("Invalid email");
    expect(rows[2]).toHaveTextContent(/not a valid email address/i);
    expect(createImport).not.toHaveBeenCalled();
  });

  it("fills empty fields of existing leads by default, and overwrites or skips only when asked", async () => {
    arrange();
    createImport.mockRejectedValue(new Error("stay on this page"));
    const user = userEvent.setup();
    renderPage();
    await uploadCsv(user);
    await user.click(screen.getByRole("button", { name: /continue to confirm/i }));

    const fill = await screen.findByRole("checkbox", {
      name: "Update existing leads: fill empty fields",
    });
    const overwrite = screen.getByRole("checkbox", { name: "Overwrite existing values" });
    expect(fill).toBeChecked();
    expect(overwrite).not.toBeChecked();
    expect(screen.getByText(/only its empty fields are filled/)).toBeInTheDocument();

    const start = async () => {
      await waitFor(() =>
        expect(screen.getByRole("button", { name: /start import/i })).toBeEnabled(),
      );
      const calls = createImport.mock.calls.length;
      await user.click(screen.getByRole("button", { name: /start import/i }));
      await waitFor(() => expect(createImport).toHaveBeenCalledTimes(calls + 1));
      return createImport.mock.calls[calls][1].existing_leads;
    };
    await user.click(overwrite);
    expect(screen.getByText(/its values are replaced/)).toBeInTheDocument();
    expect(await start()).toBe("overwrite");
    await user.click(fill);
    expect(overwrite).toBeDisabled();
    expect(await start()).toBe("skip");
  });

  it("stays on mapping and shows the error when the preview fails", async () => {
    arrange();
    previewImport.mockRejectedValueOnce(new Error("nope"));
    const user = userEvent.setup();
    renderPage();
    await uploadCsv(user);
    await user.click(screen.getByRole("button", { name: /continue to confirm/i }));

    expect(await screen.findByText("Failed to preview import")).toBeInTheDocument();
    expect(screen.queryByText("Confirm Import")).not.toBeInTheDocument();
  });

  it("refuses to map two columns onto the same field", async () => {
    arrange();
    const user = userEvent.setup();
    renderPage();
    await uploadCsv(user);

    await user.selectOptions(screen.getAllByRole("combobox")[4], "phone");
    await user.click(screen.getByRole("button", { name: /continue to confirm/i }));

    expect(
      await screen.findByText(/each field can be mapped to one column only: phone/i),
    ).toBeInTheDocument();
    expect(screen.queryByText("Confirm Import")).not.toBeInTheDocument();
    expect(createImport).not.toHaveBeenCalled();
    expect(previewImport).not.toHaveBeenCalled();
  });

  it("still requires an email column", async () => {
    arrange();
    const user = userEvent.setup();
    renderPage();
    await uploadCsv(user);

    await user.selectOptions(screen.getAllByRole("combobox")[0], "");
    await user.click(screen.getByRole("button", { name: /continue to confirm/i }));

    expect(await screen.findByText(/must map at least one column to 'email'/i)).toBeInTheDocument();
  });
});
