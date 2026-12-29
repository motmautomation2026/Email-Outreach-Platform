import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "@/lib/api-client";

const { useWorkspace } = vi.hoisted(() => ({
  useWorkspace: vi.fn(),
}));

vi.mock("@/lib/workspace-context", () => ({
  useWorkspace,
}));

const mockTeamApi = vi.hoisted(() => ({
  listTeamMembers: vi.fn(),
  listInvitations: vi.fn(),
  createInvitation: vi.fn(),
  updateMemberRole: vi.fn(),
  removeMember: vi.fn(),
  transferOwnership: vi.fn(),
  resendInvitation: vi.fn(),
  revokeInvitation: vi.fn(),
}));

vi.mock("@/lib/team-api", () => mockTeamApi);

import TeamPage from "@/app/app/team/page";
import { ToastProvider } from "@/components/ui/toast";

function renderPage() {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
    },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <ToastProvider>
        <TeamPage />
      </ToastProvider>
    </QueryClientProvider>,
  );
}

describe("TeamPage", () => {
  const user = userEvent.setup();

  beforeEach(() => {
    useWorkspace.mockReturnValue({
      activeWorkspaceId: "ws-1",
      activeWorkspace: {
        workspace_id: "ws-1",
        workspace_name: "Acme Corp",
        role_code: "OWNER",
      },
    });

    mockTeamApi.listTeamMembers.mockResolvedValue([
      {
        membership_id: "m-1",
        user_id: "u-1",
        display_name: "Alice Owner",
        email: "alice@acme.com",
        role_code: "OWNER",
        status: "ACTIVE",
        version: 1,
        joined_at: "2026-01-01T00:00:00Z",
      },
      {
        membership_id: "m-2",
        user_id: "u-2",
        display_name: "Bob Member",
        email: "bob@acme.com",
        role_code: "MEMBER",
        status: "ACTIVE",
        version: 1,
        joined_at: "2026-01-02T00:00:00Z",
      },
    ]);

    mockTeamApi.listInvitations.mockResolvedValue([
      {
        id: "inv-1",
        workspace_id: "ws-1",
        inviter_id: "u-1",
        invited_email: "charlie@acme.com",
        role_code: "MEMBER",
        status: "PENDING",
        expires_at: "2026-02-01T00:00:00Z",
        created_at: "2026-01-10T00:00:00Z",
        invite_url: null,
      },
    ]);
  });

  afterEach(() => {
    vi.clearAllMocks();
  });

  it("renders active members and pending invitations for an OWNER", async () => {
    renderPage();

    expect(await screen.findByText("Alice Owner")).toBeInTheDocument();
    expect(screen.getByText("Bob Member")).toBeInTheDocument();
    expect(screen.getByText("charlie@acme.com")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /invite teammate/i })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /transfer ownership/i })).toBeInTheDocument();
  });

  it("shows a one-time copyable link after creating an invitation", async () => {
    mockTeamApi.createInvitation.mockResolvedValue({
      id: "inv-2",
      workspace_id: "ws-1",
      inviter_id: "u-1",
      invited_email: "newuser@acme.com",
      role_code: "MEMBER",
      status: "PENDING",
      expires_at: "2026-02-08T00:00:00Z",
      created_at: "2026-02-01T00:00:00Z",
      invite_url: "https://app.example.com/auth/accept-invite?token=tok-create",
      email_delivery: "not_configured",
    });

    renderPage();

    const inviteBtn = await screen.findByRole("button", { name: /invite teammate/i });
    await user.click(inviteBtn);

    const emailInput = screen.getByLabelText(/teammate email/i);
    await user.type(emailInput, "newuser@acme.com");

    const submitBtn = screen.getByRole("button", { name: /create invitation/i });
    await user.click(submitBtn);

    await waitFor(() => {
      expect(mockTeamApi.createInvitation).toHaveBeenCalledWith("ws-1", {
        email: "newuser@acme.com",
        role_code: "MEMBER",
      });
    });

    expect(
      await screen.findByDisplayValue(
        "https://app.example.com/auth/accept-invite?token=tok-create",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText(/email delivery isn.t available yet/i)).toBeInTheDocument();
    expect(screen.getByText(/share it with newuser@acme\.com/i)).toBeInTheDocument();
    expect(screen.getByText(/shown only once and expires in 7 days/i)).toBeInTheDocument();
    expect(screen.queryByText(/queued|dispatched/i)).not.toBeInTheDocument();
  });

  it("shows a fresh one-time link after resending an invitation", async () => {
    mockTeamApi.resendInvitation.mockResolvedValue({
      id: "inv-3",
      workspace_id: "ws-1",
      inviter_id: "u-1",
      invited_email: "charlie@acme.com",
      role_code: "MEMBER",
      status: "PENDING",
      expires_at: "2026-02-08T00:00:00Z",
      created_at: "2026-02-01T00:00:00Z",
      invite_url: "https://app.example.com/auth/accept-invite?token=tok-resend",
      email_delivery: "not_configured",
    });

    renderPage();

    await user.click(await screen.findByRole("button", { name: /resend/i }));

    await waitFor(() => {
      expect(mockTeamApi.resendInvitation).toHaveBeenCalledWith("ws-1", "inv-1");
    });
    expect(
      await screen.findByDisplayValue(
        "https://app.example.com/auth/accept-invite?token=tok-resend",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText(/old one no longer works/i)).toBeInTheDocument();
    expect(screen.getByText(/share it with charlie@acme\.com/i)).toBeInTheDocument();
    expect(screen.queryByText(/resent successfully|queued|dispatched/i)).not.toBeInTheDocument();
  });

  function invitation(overrides: Record<string, unknown>) {
    return {
      id: "inv-9",
      workspace_id: "ws-1",
      inviter_id: "u-1",
      invited_email: "newuser@acme.com",
      role_code: "MEMBER",
      status: "PENDING",
      expires_at: "2026-02-08T00:00:00Z",
      created_at: "2026-02-01T00:00:00Z",
      invite_url: null,
      email_delivery: "sent",
      ...overrides,
    };
  }

  async function submitInvite() {
    await user.click(await screen.findByRole("button", { name: /invite teammate/i }));
    await user.type(screen.getByLabelText(/teammate email/i), "newuser@acme.com");
    await user.click(screen.getByRole("button", { name: /create invitation/i }));
  }

  it("says the invitation was emailed and shows no link when the email was sent", async () => {
    mockTeamApi.createInvitation.mockResolvedValue(invitation({}));
    renderPage();
    await submitInvite();

    expect(await screen.findByText("Invitation emailed to newuser@acme.com.")).toBeInTheDocument();
    expect(screen.queryByLabelText("Invitation link")).not.toBeInTheDocument();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("shows the backup link with honest wording when delivery failed", async () => {
    mockTeamApi.createInvitation.mockResolvedValue(
      invitation({
        email_delivery: "failed",
        invite_url: "https://app.example.com/auth/accept-invite?token=tok-failed",
      }),
    );
    renderPage();
    await submitInvite();

    expect(
      await screen.findByDisplayValue("https://app.example.com/auth/accept-invite?token=tok-failed"),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/We couldn.t confirm the email was sent\. Share this link as a backup\./),
    ).toBeInTheDocument();
    expect(screen.queryByText(/email delivery isn.t available yet/i)).not.toBeInTheDocument();
  });

  it("resend: says emailed when sent, backup link when failed", async () => {
    mockTeamApi.resendInvitation.mockResolvedValueOnce(
      invitation({ invited_email: "charlie@acme.com" }),
    );
    renderPage();
    await user.click(await screen.findByRole("button", { name: /resend/i }));
    expect(await screen.findByText("Invitation resent to charlie@acme.com")).toBeInTheDocument();
    expect(screen.queryByLabelText("Invitation link")).not.toBeInTheDocument();

    mockTeamApi.resendInvitation.mockResolvedValueOnce(
      invitation({
        invited_email: "charlie@acme.com",
        email_delivery: "failed",
        invite_url: "https://app.example.com/auth/accept-invite?token=tok-resend-failed",
      }),
    );
    await user.click(screen.getByRole("button", { name: /resend/i }));
    expect(
      await screen.findByDisplayValue("https://app.example.com/auth/accept-invite?token=tok-resend-failed"),
    ).toBeInTheDocument();
    expect(screen.getByText(/old one no longer works/i)).toBeInTheDocument();
    expect(screen.getByText(/We couldn.t confirm the email was sent/)).toBeInTheDocument();
    expect(screen.getByText(/the invitation email was not sent/i)).toBeInTheDocument();
  });

  it("shows the daily-limit message inside the invite dialog on 429", async () => {
    mockTeamApi.createInvitation.mockRejectedValue(
      new ApiError(
        "Daily invite limit reached (20). Try again tomorrow.",
        429,
        "invitation_daily_limit",
        null,
      ),
    );
    renderPage();
    await submitInvite();

    const dialog = await screen.findByRole("dialog");
    expect(
      await within(dialog).findByText("Daily invite limit reached (20). Try again tomorrow."),
    ).toBeInTheDocument();
  });

  it("shows the daily-limit message when a resend hits 429", async () => {
    mockTeamApi.resendInvitation.mockRejectedValue(
      new ApiError(
        "Daily invite limit reached (20). Try again tomorrow.",
        429,
        "invitation_daily_limit",
        null,
      ),
    );
    renderPage();
    await user.click(await screen.findByRole("button", { name: /resend/i }));
    expect(
      await screen.findByText("Daily invite limit reached (20). Try again tomorrow."),
    ).toBeInTheDocument();
  });

  it("allows owner to update a member role", async () => {
    mockTeamApi.updateMemberRole.mockResolvedValue({
      membership_id: "m-2",
      role_code: "ADMIN",
      version: 2,
    });

    renderPage();

    const selects = await screen.findAllByRole("combobox");
    // Bob's role selector
    expect(selects.length).toBeGreaterThan(0);
    await user.selectOptions(selects[0], "ADMIN");

    await waitFor(() => {
      expect(mockTeamApi.updateMemberRole).toHaveBeenCalledWith("ws-1", "m-2", {
        role_code: "ADMIN",
        expected_version: 1,
      });
    });
  });
});
