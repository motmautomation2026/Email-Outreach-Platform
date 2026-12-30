import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("next/navigation", () => ({ useParams: () => ({ campaign_id: "camp-1" }) }));

const campaignsApi = vi.hoisted(() => ({
  activateCampaign: vi.fn(),
  getCampaignPlanning: vi.fn(),
  getReview: vi.fn(),
  pauseCampaign: vi.fn(),
  resumeCampaign: vi.fn(),
}));
vi.mock("@/lib/workspaces-api", () => ({
  getWorkspace: vi.fn().mockResolvedValue({ timezone: "Asia/Kolkata" }),
}));
vi.mock("@/lib/campaigns-api", () => campaignsApi);

const personalizationApi = vi.hoisted(() => ({
  getPersonalization: vi.fn(),
  getGenerationProgress: vi.fn(),
}));
vi.mock("@/lib/personalization-api", () => personalizationApi);

const { useWorkspace } = vi.hoisted(() => ({ useWorkspace: vi.fn() }));
vi.mock("@/lib/workspace-context", () => ({ useWorkspace }));

import CampaignReviewPage from "./page";

function review(overrides: Record<string, unknown> = {}, preflight: Record<string, unknown> = {}) {
  return {
    campaign: {
      id: "camp-1",
      name: "Founders",
      status: "DRAFT",
      version: 2,
      campaign_type: "HYPER_PERSONALIZED",
      ...overrides,
    },
    sequence: { id: "s", campaign_id: "camp-1", revision: 1, status: "DRAFT", steps: [] },
    mailboxes: [],
    settings: null,
    audience: null,
    preflight: { ready: false, errors: [], warnings: [], ...preflight },
  };
}

function renderPage() {
  useWorkspace.mockReturnValue({ activeWorkspaceId: "ws-1", activeWorkspace: { role_code: "MANAGER" } });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <CampaignReviewPage />
    </QueryClientProvider>,
  );
}

const state = (status: string) => ({
  config: { objective: "Book demos with founders" },
  approval: { status, approved_at: null, approved_by: null },
});

describe("Review page: blank variables (I-118)", () => {
  afterEach(() => vi.clearAllMocks());

  it("warns with the count, and launches only through an explicit confirmation", async () => {
    const user = userEvent.setup();
    const message = "152 of 152 leads have no first name.";
    campaignsApi.getReview.mockResolvedValue(
      review(
        { campaign_type: "STANDARD" },
        {
          ready: true,
          warnings: [
            { code: "variable_empty", message, field_path: "audience", requires_confirmation: true },
          ],
        },
      ),
    );
    campaignsApi.activateCampaign.mockResolvedValue({});
    renderPage();

    expect(await screen.findByText(message)).toHaveClass("text-red-700");
    await user.click(screen.getByRole("button", { name: "Start Campaign" }));
    expect(campaignsApi.activateCampaign).not.toHaveBeenCalled();
    await user.click(await screen.findByRole("button", { name: "Launch with blank variables" }));
    await waitFor(() =>
      expect(campaignsApi.activateCampaign).toHaveBeenCalledWith("ws-1", "camp-1", {
        expected_version: 2,
        confirm_empty_variables: true,
      }),
    );
  });
});

describe("Review page for a hyper-personalized campaign", () => {
  afterEach(() => vi.clearAllMocks());

  it("sends preflight personalization issues to the Sequence tab, where they are fixed", async () => {
    campaignsApi.getReview.mockResolvedValue(
      review(
        {},
        {
          errors: [
            {
              code: "personalization_not_approved",
              message: "Generate sample emails and approve them before launching.",
              field_path: "personalization",
            },
          ],
        },
      ),
    );
    personalizationApi.getPersonalization.mockResolvedValue(state("NONE"));
    renderPage();
    expect(
      await screen.findByText("Generate sample emails and approve them before launching."),
    ).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Fix" })).toHaveAttribute(
      "href",
      "/app/campaigns/camp-1/sequence",
    );
  });

  it("summarizes the objective and approval", async () => {
    campaignsApi.getReview.mockResolvedValue(review());
    personalizationApi.getPersonalization.mockResolvedValue(state("APPROVED"));
    renderPage();
    expect(await screen.findByText("Objective: Book demos with founders")).toBeInTheDocument();
    expect(screen.getByText(/Sample emails approved\./)).toBeInTheDocument();
  });

  it("flags a stale approval", async () => {
    campaignsApi.getReview.mockResolvedValue(review());
    personalizationApi.getPersonalization.mockResolvedValue(state("STALE"));
    renderPage();
    expect(await screen.findByText(/Approval is out of date/)).toBeInTheDocument();
  });

  it("shows generation progress once the campaign is running", async () => {
    campaignsApi.getReview.mockResolvedValue(review({ status: "RUNNING" }));
    campaignsApi.getCampaignPlanning.mockResolvedValue({
      campaign_id: "camp-1",
      planning_status: "READY",
      enroll: null,
      render: null,
    });
    personalizationApi.getPersonalization.mockResolvedValue(state("APPROVED"));
    personalizationApi.getGenerationProgress.mockResolvedValue({
      campaign_id: "camp-1",
      pending: 9,
      succeeded: 1,
      failed: 0,
      superseded: 0,
      fallback: 0,
      oldest_pending_at: null,
      failure_codes: {},
      budget: {
        generation_used: 1,
        generation_cap: 10,
        preview_used: 0,
        preview_cap: 10,
        fetch_used: 0,
        fetch_cap: 10,
      },
    });
    renderPage();
    expect(await screen.findByTestId("pending")).toHaveTextContent("9");
  });

  it("does not load personalization data for a standard campaign", async () => {
    campaignsApi.getReview.mockResolvedValue(review({ campaign_type: "STANDARD" }));
    renderPage();
    await screen.findByText("Review");
    expect(personalizationApi.getPersonalization).not.toHaveBeenCalled();
    expect(screen.queryByText(/Sample emails/)).not.toBeInTheDocument();
  });
});
