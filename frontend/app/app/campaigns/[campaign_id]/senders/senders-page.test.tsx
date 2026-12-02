import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("next/navigation", () => ({ useParams: () => ({ campaign_id: "camp-1" }) }));

const api = vi.hoisted(() => ({
  assignCampaignMailbox: vi.fn(),
  listCampaignMailboxes: vi.fn(),
  reorderCampaignMailboxes: vi.fn(),
  unassignCampaignMailbox: vi.fn(),
}));
vi.mock("@/lib/campaigns-api", () => api);

const mailboxesApi = vi.hoisted(() => ({ listMailboxes: vi.fn() }));
vi.mock("@/lib/mailboxes-api", () => mailboxesApi);

const { useWorkspace } = vi.hoisted(() => ({ useWorkspace: vi.fn() }));
vi.mock("@/lib/workspace-context", () => ({ useWorkspace }));

const toast = vi.hoisted(() => vi.fn());
vi.mock("@/components/ui/toast", () => ({ useToast: () => ({ toast }) }));

import { ApiError } from "@/lib/api-client";

import CampaignSendersPage from "./page";

function renderPage() {
  useWorkspace.mockReturnValue({ activeWorkspaceId: "ws-1", activeWorkspace: { role_code: "MEMBER" } });
  api.listCampaignMailboxes.mockResolvedValue([]);
  mailboxesApi.listMailboxes.mockResolvedValue([
    { id: "mb-1", provider: "GMAIL", email_address: "a@example.com" },
  ]);
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <CampaignSendersPage />
    </QueryClientProvider>,
  );
}

describe("Senders tab", () => {
  afterEach(() => vi.clearAllMocks());

  it("confirms an assigned mailbox with a toast", async () => {
    api.assignCampaignMailbox.mockResolvedValue({});
    const user = userEvent.setup();
    renderPage();
    await user.click(await screen.findByRole("button", { name: "Assign" }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Mailbox added"));
  });

  it("shows the API error as a toast and inline", async () => {
    api.assignCampaignMailbox.mockRejectedValue(
      new ApiError("Mailbox assignment can only change while the campaign is DRAFT", 409, "state_conflict", null),
    );
    const user = userEvent.setup();
    renderPage();
    await user.click(await screen.findByRole("button", { name: "Assign" }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        "Mailbox assignment can only change while the campaign is DRAFT",
        "error",
      ),
    );
    expect(screen.getByText(/can only change while the campaign is DRAFT/)).toBeVisible();
  });
});
