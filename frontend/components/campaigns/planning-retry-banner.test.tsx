import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

const api = vi.hoisted(() => ({
  getCampaignPlanning: vi.fn(),
  retryCampaignPlanning: vi.fn(),
}));
vi.mock("@/lib/campaigns-api", () => api);

const { useWorkspace } = vi.hoisted(() => ({ useWorkspace: vi.fn() }));
vi.mock("@/lib/workspace-context", () => ({ useWorkspace }));

const toast = vi.hoisted(() => vi.fn());
vi.mock("@/components/ui/toast", () => ({ useToast: () => ({ toast }) }));

import { ApiError } from "@/lib/api-client";

import { PlanningRetryBanner } from "./planning-retry-banner";

const FAILED = {
  campaign_id: "camp-1",
  planning_status: "PENDING",
  enroll: null,
  render: null,
  failed_jobs: 1,
  failure_reason: "Database busy, retried 3 times",
};

function renderBanner(status = "PAUSED", role = "MANAGER") {
  useWorkspace.mockReturnValue({ activeWorkspaceId: "ws-1", activeWorkspace: { role_code: role } });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const invalidate = vi.spyOn(client, "invalidateQueries");
  render(
    <QueryClientProvider client={client}>
      <PlanningRetryBanner campaign={{ id: "camp-1", status: status as "PAUSED" }} />
    </QueryClientProvider>,
  );
  return { invalidate };
}

describe("PlanningRetryBanner", () => {
  afterEach(() => vi.clearAllMocks());

  it("shows the stored reason and retries, then refreshes the campaign", async () => {
    const user = userEvent.setup();
    api.getCampaignPlanning.mockResolvedValue(FAILED);
    api.retryCampaignPlanning.mockResolvedValue(FAILED);
    const { invalidate } = renderBanner();

    expect(await screen.findByText("Database busy, retried 3 times")).toBeInTheDocument();
    const button = screen.getByRole("button", { name: /Retry preparation/ });
    await user.click(button);

    expect(api.retryCampaignPlanning).toHaveBeenCalledWith("ws-1", "camp-1");
    expect(toast).toHaveBeenCalledWith(expect.stringContaining("Retrying preparation"));
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: ["workspace", "ws-1", "campaigns", "camp-1"],
    });
    // Disabled until the worker has picked the retry up.
    await waitFor(() => expect(screen.getByRole("button", { name: /Retrying/ })).toBeDisabled());
  });

  it("clears the old reason on retry and shows the new one if it fails again", async () => {
    const user = userEvent.setup();
    api.getCampaignPlanning.mockResolvedValue(FAILED);
    api.retryCampaignPlanning.mockResolvedValue(FAILED);
    renderBanner();

    await user.click(await screen.findByRole("button", { name: /Retry preparation/ }));
    await waitFor(() =>
      expect(screen.queryByText("Database busy, retried 3 times")).not.toBeInTheDocument(),
    );
    expect(screen.getByText(/previous error is cleared/i)).toBeInTheDocument();

    api.getCampaignPlanning.mockResolvedValue({ ...FAILED, failure_reason: "Lead list was deleted" });
    expect(await screen.findByText("Lead list was deleted", {}, { timeout: 5000 })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Retry preparation/ })).toBeEnabled();
  }, 10000);

  it("reports a failed retry", async () => {
    const user = userEvent.setup();
    api.getCampaignPlanning.mockResolvedValue(FAILED);
    api.retryCampaignPlanning.mockRejectedValue(
      new ApiError("Only a manager can retry campaign planning", 403, "forbidden", null),
    );
    renderBanner();
    await user.click(await screen.findByRole("button", { name: /Retry preparation/ }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith("Only a manager can retry campaign planning", "error"),
    );
  });

  it("is hidden when nothing failed, for drafts, and offers no button to members", async () => {
    api.getCampaignPlanning.mockResolvedValue({ ...FAILED, failed_jobs: 0 });
    renderBanner("RUNNING");
    await waitFor(() => expect(api.getCampaignPlanning).toHaveBeenCalled());
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();

    vi.clearAllMocks();
    renderBanner("DRAFT");
    expect(api.getCampaignPlanning).not.toHaveBeenCalled();

    api.getCampaignPlanning.mockResolvedValue(FAILED);
    renderBanner("PAUSED", "MEMBER");
    expect(await screen.findByText(/Ask a manager to retry/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Retry preparation/ })).not.toBeInTheDocument();
  });
});
