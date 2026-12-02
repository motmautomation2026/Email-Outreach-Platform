import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

const { push, replace } = vi.hoisted(() => ({ push: vi.fn(), replace: vi.fn() }));

vi.mock("next/navigation", () => ({
  usePathname: () => "/app/campaigns",
  useRouter: () => ({ push, replace }),
  useSearchParams: () => new URLSearchParams(),
}));

const { listCampaigns } = vi.hoisted(() => ({ listCampaigns: vi.fn() }));

vi.mock("@/lib/campaigns-api", () => ({ listCampaigns }));

const { useWorkspace } = vi.hoisted(() => ({ useWorkspace: vi.fn() }));

vi.mock("@/lib/workspace-context", () => ({ useWorkspace }));

import { CampaignsPageClient } from "./campaigns-page-client";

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

describe("CampaignsPageClient", () => {
  afterEach(() => {
    vi.clearAllMocks();
  });

  it("shows an empty read-only state for a viewer (no create button)", async () => {
    mockWorkspace("VIEWER");
    listCampaigns.mockResolvedValue({ items: [], next_cursor: null });

    renderWithClient(<CampaignsPageClient />);

    expect(await screen.findByText("No campaigns yet")).toBeInTheDocument();
    expect(
      screen.queryByRole("link", { name: /create campaign/i }),
    ).not.toBeInTheDocument();
  });

  it("shows the create button for a member", async () => {
    mockWorkspace("MEMBER");
    listCampaigns.mockResolvedValue({ items: [], next_cursor: null });

    renderWithClient(<CampaignsPageClient />);

    expect(await screen.findByText("No campaigns yet")).toBeInTheDocument();
    expect(
      screen.getAllByRole("link", { name: /create campaign/i }).length,
    ).toBeGreaterThan(0);
  });

  it("defaults to all non-archived campaigns and shows a new draft once the list is invalidated", async () => {
    mockWorkspace("MEMBER");
    listCampaigns.mockResolvedValueOnce({ items: [], next_cursor: null });
    // Same 30 s staleTime as the app's QueryProvider: a remount alone would not refetch.
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false, staleTime: 30_000 } },
    });
    render(
      <QueryClientProvider client={client}>
        <CampaignsPageClient />
      </QueryClientProvider>,
    );
    expect(await screen.findByText("No campaigns yet")).toBeInTheDocument();
    expect(listCampaigns.mock.calls[0][1]).toMatchObject({ status: null });

    listCampaigns.mockResolvedValueOnce({
      items: [
        {
          id: "camp-2",
          workspace_id: "ws-1",
          name: "New draft",
          description: null,
          status: "DRAFT",
          draft_sequence_id: null,
          draft_audience_id: null,
          current_settings_id: null,
          version: 1,
          created_at: "2026-01-01T00:00:00Z",
          updated_at: "2026-01-01T00:00:00Z",
        },
      ],
      next_cursor: null,
    });
    // What the create page does on success.
    await client.invalidateQueries({ queryKey: ["workspace", "ws-1", "campaigns"] });
    expect(await screen.findByText("New draft")).toBeInTheDocument();
  });

  it("lists campaigns with their status", async () => {
    mockWorkspace("MEMBER");
    listCampaigns.mockResolvedValue({
      items: [
        {
          id: "camp-1",
          workspace_id: "ws-1",
          name: "Q1 Outbound",
          description: null,
          status: "DRAFT",
          draft_sequence_id: null,
          draft_audience_id: null,
          current_settings_id: null,
          version: 1,
          created_at: "2026-01-01T00:00:00Z",
          updated_at: "2026-01-01T00:00:00Z",
        },
      ],
      next_cursor: null,
    });

    renderWithClient(<CampaignsPageClient />);

    expect(await screen.findByText("Q1 Outbound")).toBeInTheDocument();
    expect(screen.getByText("DRAFT")).toBeInTheDocument();
  });

  it("marks hyper-personalized campaigns and leaves standard ones unmarked", async () => {
    mockWorkspace("MEMBER");
    const base = {
      workspace_id: "ws-1",
      description: null,
      status: "DRAFT",
      draft_sequence_id: null,
      draft_audience_id: null,
      current_settings_id: null,
      version: 1,
      created_at: "2026-01-01T00:00:00Z",
      updated_at: "2026-01-02T00:00:00Z",
    };
    listCampaigns.mockResolvedValue({
      items: [
        { ...base, id: "a", name: "Founders", campaign_type: "HYPER_PERSONALIZED" },
        { ...base, id: "b", name: "Newsletter", campaign_type: "STANDARD" },
        { ...base, id: "c", name: "Legacy" },
      ],
      next_cursor: null,
    });

    renderWithClient(<CampaignsPageClient />);

    expect(await screen.findByText("Founders")).toBeInTheDocument();
    expect(screen.getAllByText("Hyper-Personalized")).toHaveLength(1);
  });
});
