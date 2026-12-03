import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

const { listMailboxes } = vi.hoisted(() => ({ listMailboxes: vi.fn() }));
vi.mock("@/lib/mailboxes-api", () => ({ listMailboxes }));

const { useWorkspace } = vi.hoisted(() => ({ useWorkspace: vi.fn() }));
vi.mock("@/lib/workspace-context", () => ({ useWorkspace }));

import { MailboxAttention } from "./mailbox-attention";

function renderWithClient(ui: React.ReactElement) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={client}>{ui}</QueryClientProvider>);
}

const base = {
  provider: "GMAIL",
  sender_display_name: null,
  health_state: "HEALTHY",
  policy_state: "ENABLED",
  policy_reason: null,
  circuit_state: "CLOSED",
  sync_state: "CURRENT",
  created_at: "2026-01-01T12:00:00Z",
  updated_at: "2026-01-01T12:00:00Z",
};

describe("MailboxAttention", () => {
  afterEach(() => vi.clearAllMocks());

  it("lists mailboxes whose replies can't be read, linking to each", async () => {
    useWorkspace.mockReturnValue({ activeWorkspaceId: "ws-1" });
    listMailboxes.mockResolvedValue([
      { ...base, id: "mb-1", email_address: "revoked@example.com", connection_state: "RECONNECT_REQUIRED" },
      { ...base, id: "mb-2", email_address: "fine@example.com", connection_state: "CONNECTED", reply_sync_status: "ENABLED" },
    ]);

    renderWithClient(<MailboxAttention />);

    expect(await screen.findByText("A mailbox needs attention")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "revoked@example.com" })).toHaveAttribute("href", "/app/mailboxes/mb-1");
    expect(screen.getByText(/Replies can't be read/)).toBeInTheDocument();
    expect(screen.queryByText("fine@example.com")).not.toBeInTheDocument();
  });

  it("renders nothing when every mailbox can read replies", async () => {
    useWorkspace.mockReturnValue({ activeWorkspaceId: "ws-1" });
    listMailboxes.mockResolvedValue([
      { ...base, id: "mb-2", email_address: "fine@example.com", connection_state: "CONNECTED", reply_sync_status: "ENABLED" },
    ]);

    const { container } = renderWithClient(<MailboxAttention />);

    await vi.waitFor(() => expect(listMailboxes).toHaveBeenCalled());
    expect(container).toBeEmptyDOMElement();
  });
});
