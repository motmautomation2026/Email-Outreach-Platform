import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const { useWorkspace } = vi.hoisted(() => ({
  useWorkspace: vi.fn(),
}));

vi.mock("@/lib/workspace-context", () => ({
  useWorkspace,
}));

// The HTTP layer is mocked, not lib/notifications-api: SCRUM-185 was the page and
// the API disagreeing about the response, which a mocked client cannot show.
const { apiRequest } = vi.hoisted(() => ({ apiRequest: vi.fn() }));
vi.mock("@/lib/api-client", async (original) => ({
  ...(await original<typeof import("@/lib/api-client")>()),
  apiRequest,
}));

// As returned by GET /workspaces/{id}/notifications (NotificationListOut).
const LIST = {
  items: [
    {
      id: "notif-1",
      workspace_id: "ws-1",
      recipient_user_id: "u-1",
      type: "mailbox.reconnect_required",
      summary: "Reconnect sender@acme.test",
      resource_link: "/app/mailboxes/mb-1",
      read_at: null,
      created_at: "2026-03-01T12:00:00Z",
    },
    {
      id: "notif-2",
      workspace_id: "ws-1",
      recipient_user_id: "u-1",
      type: "campaign.planning_failed",
      summary: null,
      resource_link: null,
      read_at: "2026-03-01T12:30:00Z",
      created_at: "2026-03-01T12:00:00Z",
    },
  ],
  total: 2,
  unread_count: 1,
};

import NotificationsPage from "@/app/app/notifications/page";

function renderPage() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <NotificationsPage />
    </QueryClientProvider>,
  );
}

describe("NotificationsPage", () => {
  const user = userEvent.setup();

  beforeEach(() => {
    useWorkspace.mockReturnValue({
      activeWorkspaceId: "ws-1",
    });

    apiRequest.mockImplementation(async (path: string, init?: { method?: string }) => ({
      data: init?.method === "POST" ? { marked_read: 1 } : LIST,
    }));
  });

  afterEach(() => {
    vi.clearAllMocks();
  });

  it("renders the API's notifications with their link and the unread count", async () => {
    renderPage();

    expect(await screen.findByText("Reconnect sender@acme.test")).toBeInTheDocument();
    expect(screen.getByText("Notification")).toBeInTheDocument(); // no summary
    expect(screen.getByRole("link", { name: /view details/i })).toHaveAttribute(
      "href",
      "/app/mailboxes/mb-1",
    );
    expect(screen.getByText("1")).toBeInTheDocument(); // Unread tab count
  });

  it.each([
    [/mark all as read/i, "/api/v1/workspaces/ws-1/notifications/mark-all-read"],
    [/^read$/i, "/api/v1/workspaces/ws-1/notifications/notif-1/read"],
  ])("posts when %s is clicked", async (name, path) => {
    renderPage();
    await user.click(await screen.findByRole("button", { name }));
    await waitFor(() =>
      expect(apiRequest).toHaveBeenCalledWith(path, expect.objectContaining({ method: "POST" })),
    );
  });
});
