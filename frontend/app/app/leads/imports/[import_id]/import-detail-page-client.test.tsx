import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
  useSearchParams: () => new URLSearchParams(),
}));

const { getImport, listImportRowResults } = vi.hoisted(() => ({
  getImport: vi.fn(),
  listImportRowResults: vi.fn(),
}));

vi.mock("@/lib/imports-api", () => ({ getImport, listImportRowResults }));
vi.mock("@/lib/erasure-api", () => ({ IMPORT_CONFIRMATION: "DELETE", purgeImport: vi.fn() }));
vi.mock("@/lib/permissions", () => ({ canEraseData: () => false }));
vi.mock("@/lib/workspace-context", () => ({
  useWorkspace: () => ({ activeWorkspaceId: "ws-1", activeWorkspace: { role_code: "OWNER" } }),
}));

import { ImportDetailPageClient } from "./import-detail-page-client";

function job(overrides: Record<string, unknown> = {}) {
  return {
    id: "import-1",
    workspace_id: "ws-1",
    initiator_id: "u-1",
    import_kind: "LEADS",
    mapping: { columns: { email: "email" }, blank_lines_skipped: 2 },
    list_id: null,
    status: "COMPLETED_WITH_ERRORS",
    total_rows: 4,
    processed_rows: 4,
    accepted_rows: 1,
    duplicate_rows: 2,
    rejected_rows: 1,
    failure_summary: null,
    version: 1,
    created_at: "2026-12-01T10:00:00Z",
    updated_at: "2026-12-01T10:00:00Z",
    ...overrides,
  };
}

function renderPage() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <ImportDetailPageClient importId="import-1" />
    </QueryClientProvider>,
  );
}

describe("ImportDetailPageClient", () => {
  it("lists every row with a status and reason, and counts that add up", async () => {
    getImport.mockResolvedValue(job());
    listImportRowResults.mockResolvedValue({
      items: [
        { row_number: 1, status: "ACCEPTED", lead_id: "l-1", suppression_id: null, validation_reason: null },
        { row_number: 2, status: "DUPLICATE", lead_id: "l-1", suppression_id: null, validation_reason: "duplicate_in_file" },
        { row_number: 3, status: "DUPLICATE", lead_id: "l-2", suppression_id: null, validation_reason: "already_exists" },
        { row_number: 4, status: "REJECTED", lead_id: null, suppression_id: null, validation_reason: "invalid_email" },
      ],
      next_cursor: null,
      summary: [
        { status: "ACCEPTED", reason: null, count: 1 },
        { status: "DUPLICATE", reason: "already_exists", count: 1 },
        { status: "DUPLICATE", reason: "duplicate_in_file", count: 1 },
        { status: "REJECTED", reason: "invalid_email", count: 1 },
      ],
    });
    renderPage();

    expect(await screen.findByTestId("import-results-summary")).toHaveTextContent(
      "4 rows: 1 created, 1 unchanged (already existed), 1 duplicate in file, 1 invalid email · 2 blank lines skipped",
    );
    const rows = within(screen.getByRole("table")).getAllByRole("row").slice(1);
    expect(rows).toHaveLength(4);
    expect(rows[0]).toHaveTextContent("Imported");
    expect(rows[0]).toHaveTextContent("New lead created");
    expect(rows[1]).toHaveTextContent("Duplicate in file");
    expect(rows[2]).toHaveTextContent("Already exists");
    expect(rows[2]).toHaveTextContent(/nothing in this row changed it/i);
    expect(rows[3]).toHaveTextContent("Invalid email");
  });

  it("reports created, updated and unchanged leads", async () => {
    getImport.mockResolvedValue(job({ accepted_rows: 1, duplicate_rows: 151, rejected_rows: 0 }));
    listImportRowResults.mockResolvedValue({
      items: [
        { row_number: 1, status: "DUPLICATE", lead_id: "l-1", suppression_id: null, validation_reason: "updated_existing:phone_invalid_left_blank" },
      ],
      next_cursor: null,
      summary: [
        { status: "ACCEPTED", reason: null, count: 1 },
        { status: "DUPLICATE", reason: "updated_existing", count: 149 },
        { status: "DUPLICATE", reason: "already_exists", count: 2 },
      ],
    });
    renderPage();

    expect(await screen.findByTestId("import-results-summary")).toHaveTextContent(
      "152 rows: 1 created, 149 updated, 2 unchanged (already existed)",
    );
    expect(screen.getByText("Created / Updated").nextSibling).toHaveTextContent("1 / 149");
    expect(screen.getByText("Unchanged duplicates / Rejected").nextSibling).toHaveTextContent("2 / 0");
    const row = within(screen.getByRole("table")).getAllByRole("row")[1];
    expect(row).toHaveTextContent("Updated");
    expect(row).toHaveTextContent("phone number not valid, left blank");
  });

  it("explains rows recorded before duplicate reasons existed, and other reasons", async () => {
    getImport.mockResolvedValue(job({ mapping: { columns: { email: "email" } } }));
    listImportRowResults.mockResolvedValue({
      items: [
        { row_number: 1, status: "DUPLICATE", lead_id: "l-1", suppression_id: null, validation_reason: null },
        { row_number: 2, status: "ACCEPTED", lead_id: "l-2", suppression_id: null, validation_reason: "ignored_invalid:phone,website" },
        { row_number: 3, status: "REJECTED", lead_id: null, suppression_id: null, validation_reason: "invalid_field:First name must be 200 characters or fewer" },
        { row_number: 4, status: "ACCEPTED", lead_id: "l-4", suppression_id: null, validation_reason: "phone_invalid_left_blank:website" },
      ],
      next_cursor: null,
      summary: [
        { status: "ACCEPTED", reason: "ignored_invalid", count: 1 },
        { status: "DUPLICATE", reason: null, count: 1 },
        { status: "REJECTED", reason: "invalid_field", count: 1 },
      ],
    });
    renderPage();

    expect(await screen.findByTestId("import-results-summary")).toHaveTextContent(
      "3 rows: 1 created, 1 duplicate, 1 invalid value",
    );
    const rows = within(screen.getByRole("table")).getAllByRole("row").slice(1);
    expect(rows[0]).toHaveTextContent(/already exists or appears earlier/i);
    expect(rows[1]).toHaveTextContent("invalid values ignored: phone, website");
    expect(rows[2]).toHaveTextContent("First name must be 200 characters or fewer");
    expect(rows[3]).toHaveTextContent(
      "New lead created; phone number not valid, left blank; invalid values ignored: website",
    );
  });
});
