import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

const api = vi.hoisted(() => ({
  commitAudience: vi.fn(),
  getAudienceCaptureStatus: vi.fn(),
  getCommittedAudience: vi.fn(),
  selectAudience: vi.fn(),
  getImport: vi.fn(),
  listImportRowResults: vi.fn(),
  createLeadList: vi.fn(),
  selectSupplement: vi.fn(),
  listSupplements: vi.fn(),
  enrollSupplement: vi.fn(),
}));

vi.mock("@/lib/campaigns-api", () => ({
  commitAudience: api.commitAudience,
  getAudienceCaptureStatus: api.getAudienceCaptureStatus,
  getCommittedAudience: api.getCommittedAudience,
  selectAudience: api.selectAudience,
  selectSupplement: api.selectSupplement,
  listSupplements: api.listSupplements,
  enrollSupplement: api.enrollSupplement,
}));
vi.mock("@/lib/imports-api", () => ({
  getImport: api.getImport,
  listImportRowResults: api.listImportRowResults,
}));
vi.mock("@/lib/leads-api", () => ({ createLeadList: api.createLeadList }));

// The wizard itself is covered by its own tests; here it just finishes an import.
vi.mock("@/app/app/leads/imports/new/new-import-page-client", () => ({
  NewImportPageClient: ({
    createTargetList,
    onImported,
  }: {
    createTargetList: () => Promise<string>;
    onImported: (job: unknown) => void;
  }) => (
    <button
      type="button"
      onClick={async () => {
        const listId = await createTargetList();
        onImported({
          id: "import-1",
          list_id: listId,
          status: "COMPLETED",
          processed_rows: 3,
          total_rows: 3,
          accepted_rows: 2,
          duplicate_rows: 1,
          rejected_rows: 1,
          failure_summary: null,
        });
      }}
    >
      finish import
    </button>
  ),
}));

import { AudienceCsvImportDialog } from "./audience-csv-import-dialog";

const READY_AUDIENCE = {
  id: "audience-2",
  status: "READY",
  accepted_count: 5,
  processed_count: 5,
  total_candidates: 5,
  error_reason: null,
};

function arrange() {
  api.createLeadList.mockResolvedValue({ id: "new-list" });
  api.listImportRowResults.mockResolvedValue({
    summary: [{ status: "DUPLICATE", reason: "updated_existing", count: 1 }],
  });
  api.getCommittedAudience.mockResolvedValue({
    id: "audience-1",
    status: "READY",
    is_committed: true,
    selected_list_ids: ["list-a", "new-list"],
    selected_lead_ids: ["lead-x"],
  });
  api.selectAudience.mockResolvedValue({ id: "audience-2", status: "CAPTURING" });
  api.getAudienceCaptureStatus.mockResolvedValue(READY_AUDIENCE);
  api.commitAudience.mockResolvedValue({ ...READY_AUDIENCE, is_committed: true });
  const onChanged = vi.fn();
  render(
    <AudienceCsvImportDialog
      open
      onOpenChange={vi.fn()}
      workspaceId="ws-1"
      campaignId="camp-1"
      campaignName="Spring outreach"
      onChanged={onChanged}
    />,
  );
  return { onChanged };
}

describe("AudienceCsvImportDialog", () => {
  afterEach(() => {
    vi.clearAllMocks();
  });

  it("adds the imported list to what is already selected and commits it", async () => {
    const { onChanged } = arrange();

    await userEvent.setup().click(screen.getByRole("button", { name: "finish import" }));

    await screen.findByText(/campaign audience now has 5 eligible leads/i);
    expect(screen.getByText(/1 already existed, 1 updated/)).toBeTruthy();
    expect(api.createLeadList).toHaveBeenCalledWith(
      "ws-1",
      expect.stringContaining("Spring outreach - CSV import"),
    );
    // The earlier selection is kept, the new list is added once.
    expect(api.selectAudience).toHaveBeenCalledWith("ws-1", "camp-1", {
      list_ids: ["list-a", "new-list"],
      lead_ids: ["lead-x"],
    });
    expect(api.commitAudience).toHaveBeenCalledWith("ws-1", "camp-1", "audience-2");
    expect(onChanged).toHaveBeenCalled();
    expect(screen.getByRole("button", { name: /import another file/i })).toBeTruthy();
  });

  it("does not carry over a failed or abandoned selection", async () => {
    arrange();
    api.getCommittedAudience.mockResolvedValue({
      id: "audience-0",
      status: "FAILED",
      is_committed: false,
      selected_list_ids: ["old-list"],
      selected_lead_ids: ["old-lead"],
    });

    await userEvent.setup().click(screen.getByRole("button", { name: "finish import" }));

    await screen.findByText(/campaign audience now has/i);
    expect(api.selectAudience).toHaveBeenCalledWith("ws-1", "camp-1", {
      list_ids: ["new-list"],
      lead_ids: [],
    });
  });

  it("says the leads are saved when the audience step fails", async () => {
    arrange();
    api.selectAudience.mockRejectedValue(new Error("An audience capture is already in progress."));

    await userEvent.setup().click(screen.getByRole("button", { name: "finish import" }));

    await screen.findByText(/already in progress/i);
    expect(screen.getByText(/saved in a new lead list/i)).toBeTruthy();
    expect(api.commitAudience).not.toHaveBeenCalled();
  });

  it("adds the file's leads to a paused campaign as added leads and shows what happened", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      api.createLeadList.mockResolvedValue({ id: "new-list" });
      api.selectSupplement.mockResolvedValue({ id: "sup-1", status: "CAPTURING" });
      const base = {
        id: "sup-1",
        status: "READY",
        accepted_count: 2,
        excluded_count: 1,
        exclusions: { already_enrolled: 1 },
        enrolled_count: 0,
        skipped_count: 0,
        enroll_state: "NOT_STARTED",
        render_state: "NOT_STARTED",
      };
      api.listSupplements
        .mockResolvedValueOnce([base])
        .mockResolvedValue([
          { ...base, enroll_state: "READY", render_state: "READY", enrolled_count: 1, skipped_count: 1 },
        ]);
      api.enrollSupplement.mockResolvedValue({ ...base, enroll_state: "PENDING" });
      render(
        <AudienceCsvImportDialog
          open
          mode="supplement"
          onOpenChange={vi.fn()}
          workspaceId="ws-1"
          campaignId="camp-1"
          campaignName="Spring outreach"
          onChanged={vi.fn()}
        />,
      );
      await userEvent
        .setup({ advanceTimers: vi.advanceTimersByTime })
        .click(screen.getByRole("button", { name: "finish import" }));

      expect(await screen.findByText(/Imported 2 new leads \(1 already existed, 1 updated\), 1 row skipped/)).toBeTruthy();
      expect(screen.getByText("1 lead added to the campaign.")).toBeTruthy();
      expect(screen.getByText(/Not added: 1 already in this campaign/)).toBeTruthy();
      expect(screen.getByText(/1 deleted, archived or unsubscribed after they were checked/)).toBeTruthy();
      expect(screen.getByRole("link", { name: /see why rows were skipped/i })).toHaveAttribute(
        "href",
        "/app/leads/imports/import-1",
      );
      expect(api.selectSupplement).toHaveBeenCalledWith("ws-1", "camp-1", {
        list_ids: ["new-list"],
        lead_ids: [],
      });
      expect(api.enrollSupplement).toHaveBeenCalledWith("ws-1", "camp-1", "sup-1");
      expect(api.selectAudience).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
    }
  });
});
