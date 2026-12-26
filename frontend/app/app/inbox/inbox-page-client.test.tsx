import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

const { push, replace } = vi.hoisted(() => ({ push: vi.fn(), replace: vi.fn() }));

let searchParamsMock = new URLSearchParams();

vi.mock("next/navigation", () => ({
  usePathname: () => "/app/inbox",
  useRouter: () => ({ push, replace }),
  useSearchParams: () => searchParamsMock,
}));

const {
  listConversations,
  getConversation,
  getInboxSyncStatus,
  markConversationRead,
  markConversationUnread,
  archiveConversation,
  unarchiveConversation,
} = vi.hoisted(() => ({
  listConversations: vi.fn(),
  getConversation: vi.fn(),
  getInboxSyncStatus: vi.fn(),
  markConversationRead: vi.fn(),
  markConversationUnread: vi.fn(),
  archiveConversation: vi.fn(),
  unarchiveConversation: vi.fn(),
}));

vi.mock("@/lib/inbox-api", () => ({
  listConversations,
  getConversation,
  getInboxSyncStatus,
  markConversationRead,
  markConversationUnread,
  archiveConversation,
  unarchiveConversation,
}));

const { useWorkspace } = vi.hoisted(() => ({ useWorkspace: vi.fn() }));
vi.mock("@/lib/workspace-context", () => ({
  useWorkspace,
  signedInUserId: () => Promise.resolve("user-1"),
}));

import { InboxPageClient } from "./inbox-page-client";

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

describe("InboxPageClient", () => {
  afterEach(() => {
    vi.clearAllMocks();
    window.localStorage.clear();
    searchParamsMock = new URLSearchParams();
  });

  it("renders empty state when there are no conversations", async () => {
    mockWorkspace("MEMBER");
    listConversations.mockResolvedValue({ items: [], next_cursor: null, unread_count: 0 });
    getInboxSyncStatus.mockResolvedValue({ mailboxes: [] });

    renderWithClient(<InboxPageClient />);

    expect(await screen.findByText("Unified Inbox")).toBeInTheDocument();
    expect(await screen.findByText("No conversations")).toBeInTheDocument();
  });

  it("lists conversations with participant, subject, and unread count badge", async () => {
    mockWorkspace("MEMBER");
    listConversations.mockResolvedValue({
      items: [
        {
          id: "conv-1",
          mailbox_id: "mb-1",
          mailbox_address: "sales@company.com",
          mailbox_provider: "GMAIL",
          campaign_id: "camp-1",
          campaign_name: "Outreach 2026",
          subject: "Partnership Inquiry",
          snippet: "Looking forward to hearing from you.",
          latest_activity_at: "2026-09-24T10:00:00Z",
          is_read: false,
          read_at: null,
          archived_at: null,
          participant_email: "alice@acme.com",
          participant_name: "Alice Smith",
          reply_status: "MATCHED",
          message_count: 2,
        },
      ],
      next_cursor: null,
      unread_count: 1,
    });
    getInboxSyncStatus.mockResolvedValue({
      mailboxes: [
        {
          mailbox_id: "mb-1",
          email_address: "sales@company.com",
          provider: "GMAIL",
          connection_status: "CONNECTED",
          sync_scope: "INBOX",
          sync_status: "HEALTHY",
          last_complete_at: "2026-09-24T10:00:00Z",
          failure_count: 0,
        },
      ],
    });

    renderWithClient(<InboxPageClient />);

    expect(await screen.findByText("Alice Smith")).toBeInTheDocument();
    expect(screen.getByText("Partnership Inquiry")).toBeInTheDocument();
    expect(screen.getByText("1 unread")).toBeInTheDocument();
    expect(screen.getByText("sales@company.com")).toBeInTheDocument();
  });

  it("renders conversation detail thread when conversation is selected", async () => {
    mockWorkspace("MEMBER");
    searchParamsMock = new URLSearchParams("cid=conv-1");

    listConversations.mockResolvedValue({
      items: [
        {
          id: "conv-1",
          mailbox_id: "mb-1",
          mailbox_address: "sales@company.com",
          mailbox_provider: "GMAIL",
          campaign_id: null,
          campaign_name: null,
          subject: "Demo Discussion",
          snippet: "Sure, let us talk.",
          latest_activity_at: "2026-09-24T10:00:00Z",
          is_read: false,
          read_at: null,
          archived_at: null,
          participant_email: "bob@acme.com",
          participant_name: "Bob Jones",
          reply_status: "MATCHED",
          message_count: 1,
        },
      ],
      next_cursor: null,
      unread_count: 1,
    });

    getConversation.mockResolvedValue({
      id: "conv-1",
      workspace_id: "ws-1",
      mailbox_id: "mb-1",
      mailbox_address: "sales@company.com",
      mailbox_provider: "GMAIL",
      campaign_id: null,
      campaign_name: null,
      subject: "Demo Discussion",
      latest_activity_at: "2026-09-24T10:00:00Z",
      created_at: "2026-09-24T09:00:00Z",
      is_read: false,
      read_at: null,
      archived_at: null,
      reply_status: "MATCHED",
      participant_email: "bob@acme.com",
      participant_name: "Bob Jones",
      lead_id: null,
      lead_company: null,
      messages: [
        {
          id: "msg-1",
          direction: "INBOUND",
          sender_email: "bob@acme.com",
          sender_name: "Bob Jones",
          recipient_email: "sales@company.com",
          recipient_name: null,
          subject: "Demo Discussion",
          content_text: "Sure, let us talk tomorrow at 2pm.",
          content_html: null,
          timestamp: "2026-09-24T10:00:00Z",
          status: null,
          sequence_step_id: null,
          association_status: "MATCHED",
          classification: "HUMAN_REPLY",
        },
      ],
    });

    getInboxSyncStatus.mockResolvedValue({ mailboxes: [] });

    renderWithClient(<InboxPageClient />);

    expect(await screen.findByText("Sure, let us talk tomorrow at 2pm.")).toBeInTheDocument();
    expect(screen.getAllByText("Bob Jones").length).toBeGreaterThanOrEqual(1);
    expect(screen.getByRole("button", { name: /mark read/i })).toBeInTheDocument();
    // For MEMBER, Archive button is NOT shown
    expect(screen.queryByRole("button", { name: /^archive$/i })).not.toBeInTheDocument();
  });

  it("renders a sent email's HTML only inside a sandboxed iframe (I-88-sec)", async () => {
    mockWorkspace("MEMBER");
    searchParamsMock = new URLSearchParams("cid=conv-1");
    listConversations.mockResolvedValue({ items: [], next_cursor: null, unread_count: 0 });
    getInboxSyncStatus.mockResolvedValue({ mailboxes: [] });
    const overlay =
      '<a id="overlay" href="https://evil.example" style="position:fixed;inset:0;z-index:99999">Session expired</a>';
    getConversation.mockResolvedValue({
      id: "conv-1",
      workspace_id: "ws-1",
      mailbox_id: "mb-1",
      mailbox_address: "sales@company.com",
      mailbox_provider: "GMAIL",
      campaign_id: null,
      campaign_name: null,
      subject: "Hello",
      latest_activity_at: "2026-09-24T10:00:00Z",
      created_at: "2026-09-24T09:00:00Z",
      is_read: true,
      read_at: null,
      archived_at: null,
      reply_status: "NONE",
      participant_email: "bob@acme.com",
      participant_name: "Bob",
      lead_id: null,
      lead_company: null,
      messages: [
        {
          id: "msg-1",
          direction: "OUTBOUND",
          sender_email: "sales@company.com",
          sender_name: "Sales",
          recipient_email: "bob@acme.com",
          recipient_name: null,
          subject: "Hello",
          content_text: null,
          content_html: `<p>Hi Bob</p>${overlay}`,
          timestamp: "2026-09-24T10:00:00Z",
          status: "SENT",
          sequence_step_id: null,
          association_status: null,
          classification: null,
        },
      ],
    });

    const { container } = renderWithClient(<InboxPageClient />);

    const frame = await screen.findByTitle("Sent email: Hello");
    expect(frame.tagName).toBe("IFRAME");
    // No scripts and no same-origin access: an empty sandbox.
    expect(frame.getAttribute("sandbox")).toBe("");
    expect(frame.getAttribute("srcdoc")).toContain(overlay);
    // The email's markup never enters the app's own document.
    expect(container.querySelector("#overlay")).toBeNull();
    expect(screen.queryByText("Hi Bob")).not.toBeInTheDocument();
  });

  it("shows Archive button for MANAGER role and executes archive mutation", async () => {
    mockWorkspace("MANAGER");
    searchParamsMock = new URLSearchParams("cid=conv-1");

    listConversations.mockResolvedValue({ items: [], next_cursor: null, unread_count: 0 });
    getInboxSyncStatus.mockResolvedValue({ mailboxes: [] });

    getConversation.mockResolvedValue({
      id: "conv-1",
      workspace_id: "ws-1",
      mailbox_id: "mb-1",
      mailbox_address: "sales@company.com",
      mailbox_provider: "GMAIL",
      campaign_id: null,
      campaign_name: null,
      subject: "Old Thread",
      latest_activity_at: "2026-09-24T10:00:00Z",
      created_at: "2026-09-24T09:00:00Z",
      is_read: true,
      read_at: "2026-09-24T10:00:00Z",
      archived_at: null,
      reply_status: "NONE",
      participant_email: "carol@client.com",
      participant_name: "Carol",
      lead_id: null,
      lead_company: null,
      messages: [],
    });

    archiveConversation.mockResolvedValue({
      id: "conv-1",
      is_read: true,
      read_at: "2026-09-24T10:00:00Z",
      archived_at: "2026-09-24T10:05:00Z",
      updated_at: "2026-09-24T10:05:00Z",
    });

    renderWithClient(<InboxPageClient />);

    const archiveBtn = await screen.findByRole("button", { name: /^archive$/i });
    expect(archiveBtn).toBeInTheDocument();

    await userEvent.click(archiveBtn);
    expect(archiveConversation).toHaveBeenCalledWith("ws-1", "conv-1");
  });

  it("tags replies not linked to a lead, and test-send replies", async () => {
    mockWorkspace("MEMBER");
    const row = {
      mailbox_id: "mb-1",
      mailbox_address: "sales@company.com",
      mailbox_provider: "GMAIL",
      campaign_id: null,
      campaign_name: null,
      snippet: "",
      latest_activity_at: "2026-09-24T10:00:00Z",
      is_read: false,
      read_at: null,
      archived_at: null,
      participant_name: null,
      reply_status: "UNRESOLVED",
      message_count: 1,
    };
    listConversations.mockResolvedValue({
      items: [
        { ...row, id: "c-colleague", subject: "Re: intro", participant_email: "bob@acme.com", is_linked: false, is_test_reply: false },
        { ...row, id: "c-test", subject: "Re: Test Email", participant_email: "me@me.com", is_linked: false, is_test_reply: true },
        { ...row, id: "c-lead", subject: "Re: pricing", participant_email: "lead@acme.com", reply_status: "MATCHED", is_linked: true },
      ],
      next_cursor: null,
      unread_count: 3,
    });
    getInboxSyncStatus.mockResolvedValue({ mailboxes: [] });

    renderWithClient(<InboxPageClient />);

    expect(await screen.findByText("bob@acme.com")).toBeInTheDocument();
    expect(screen.getAllByText("Not linked to a lead", { selector: "span" })).toHaveLength(2);
    expect(screen.getAllByText("Test")).toHaveLength(1);
  });

  it("filters to replies not linked to a lead", async () => {
    const user = userEvent.setup();
    mockWorkspace("MEMBER");
    listConversations.mockResolvedValue({ items: [], next_cursor: null, unread_count: 0 });
    getInboxSyncStatus.mockResolvedValue({ mailboxes: [] });

    const view = renderWithClient(<InboxPageClient />);
    await user.selectOptions(await screen.findByRole("combobox", { name: "Show" }), "Not linked to a lead");
    expect(push).toHaveBeenCalledWith("/app/inbox?filter=UNLINKED");
    view.unmount();

    searchParamsMock = new URLSearchParams("filter=UNLINKED");
    renderWithClient(<InboxPageClient />);
    await vi.waitFor(() =>
      expect(listConversations).toHaveBeenLastCalledWith("ws-1", expect.objectContaining({ filter: "UNLINKED" })),
    );
  });

  describe("tabs", () => {
    const empty = (leads: number[]) => ({
      items: [],
      next_cursor: null,
      has_more: false,
      unread_count: 0,
      tab_counts: {
        REPLIES: { conversations: 5, leads: leads[0] },
        AUTO: { conversations: 3, leads: leads[1] },
        ALL: { conversations: 8, leads: leads[2] },
      },
    });

    it("opens on real replies, with every tab's count and the number of leads", async () => {
      mockWorkspace("MEMBER");
      listConversations.mockResolvedValue(empty([4, 1, 5]));
      getInboxSyncStatus.mockResolvedValue({ mailboxes: [] });
      renderWithClient(<InboxPageClient />);

      expect(await screen.findByText("4 leads replied")).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Replies 5" })).toHaveAttribute("aria-pressed", "true");
      expect(screen.getByRole("button", { name: "Auto-replies 3" })).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "All 8" })).toBeInTheDocument();
      // The server filters; the first request already names the tab.
      expect(listConversations.mock.calls[0]).toEqual(["ws-1", expect.objectContaining({ tab: "REPLIES" })]);
    });

    it("remembers the chosen tab for the signed-in person", async () => {
      const user = userEvent.setup();
      mockWorkspace("MEMBER");
      listConversations.mockResolvedValue(empty([4, 1, 5]));
      getInboxSyncStatus.mockResolvedValue({ mailboxes: [] });
      const view = renderWithClient(<InboxPageClient />);
      await user.click(await screen.findByRole("button", { name: "Auto-replies 3" }));
      expect(push).toHaveBeenCalledWith("/app/inbox?tab=AUTO");
      view.unmount();
      listConversations.mockClear();

      renderWithClient(<InboxPageClient />);
      expect(await screen.findByText("1 lead sent only automatic answers")).toBeInTheDocument();
      expect(listConversations.mock.calls.map(([, params]) => params.tab)).toEqual(["AUTO"]);
      expect(window.localStorage.getItem("inbox-tab:user-1")).toBe("AUTO");
    });

    it("loads further pages of the same tab", async () => {
      const user = userEvent.setup();
      mockWorkspace("MEMBER");
      searchParamsMock = new URLSearchParams("tab=ALL");
      listConversations.mockResolvedValue({ ...empty([4, 1, 5]), next_cursor: "next" });
      getInboxSyncStatus.mockResolvedValue({ mailboxes: [] });
      renderWithClient(<InboxPageClient />);
      await user.click(await screen.findByRole("button", { name: "Load more" }));
      await vi.waitFor(() =>
        expect(listConversations).toHaveBeenLastCalledWith(
          "ws-1",
          expect.objectContaining({ tab: "ALL", cursor: "next" }),
        ),
      );
    });
  });
});
