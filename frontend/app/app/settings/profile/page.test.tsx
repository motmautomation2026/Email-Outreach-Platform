import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const { getMe, updateMe, updateUser, reauthenticate } = vi.hoisted(() => ({
  getMe: vi.fn(),
  updateMe: vi.fn(),
  updateUser: vi.fn(),
  reauthenticate: vi.fn(),
}));

vi.mock("@/lib/workspaces-api", () => ({ getMe, updateMe }));
vi.mock("@/lib/supabase/client", () => ({
  createClient: () => ({ auth: { updateUser, reauthenticate } }),
}));
vi.mock("@/lib/workspace-context", () => ({
  useWorkspace: () => ({
    activeWorkspaceId: "ws-1",
    activeWorkspace: { role_code: "MANAGER", workspace_name: "Acme" },
  }),
}));

import ProfileSettingsPage from "@/app/app/settings/profile/page";

function renderPage() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <ProfileSettingsPage />
    </QueryClientProvider>,
  );
}

describe("ProfileSettingsPage", () => {
  beforeEach(() => {
    getMe.mockResolvedValue({ id: "u-1", display_name: "Ada", email: "ada@example.com" });
    updateUser.mockResolvedValue({ data: {}, error: null });
    reauthenticate.mockResolvedValue({ data: {}, error: null });
  });

  afterEach(() => {
    vi.clearAllMocks();
  });

  it("renders the user's name, read-only email and role, and links to notifications", async () => {
    renderPage();
    expect(await screen.findByLabelText("Display name")).toHaveValue("Ada");
    const email = screen.getByLabelText("Email");
    expect(email).toHaveValue("ada@example.com");
    expect(email).toHaveAttribute("readonly");
    expect(screen.getByText("MANAGER")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /notification settings/i })).toHaveAttribute(
      "href",
      "/app/settings/notifications",
    );
  });

  it("saves a trimmed display name and shows success", async () => {
    const user = userEvent.setup();
    updateMe.mockResolvedValue({ id: "u-1", display_name: "Ada L", email: "ada@example.com" });
    renderPage();
    const input = await screen.findByLabelText("Display name");
    await user.clear(input);
    await user.type(input, "  Ada L  ");
    await user.click(screen.getByRole("button", { name: "Save name" }));
    expect(updateMe).toHaveBeenCalledWith("Ada L");
    expect(await screen.findByText("Display name saved.")).toBeInTheDocument();
  });

  it("shows an error when the save fails", async () => {
    const user = userEvent.setup();
    updateMe.mockRejectedValue(new Error("boom"));
    renderPage();
    await screen.findByLabelText("Display name");
    await user.click(screen.getByRole("button", { name: "Save name" }));
    expect(await screen.findByText("Could not save your display name.")).toBeInTheDocument();
  });

  it("rejects an empty display name without calling the API", async () => {
    const user = userEvent.setup();
    renderPage();
    await user.clear(await screen.findByLabelText("Display name"));
    await user.type(screen.getByLabelText("Display name"), "   ");
    await user.click(screen.getByRole("button", { name: "Save name" }));
    expect(await screen.findByText("Display name is required")).toBeInTheDocument();
    expect(updateMe).not.toHaveBeenCalled();
  });

  it("rejects a too-short password", async () => {
    const user = userEvent.setup();
    renderPage();
    await user.type(await screen.findByLabelText("New password"), "short");
    await user.type(screen.getByLabelText("Confirm new password"), "short");
    await user.click(screen.getByRole("button", { name: "Change password" }));
    expect(
      await screen.findByText("Password must be at least 8 characters"),
    ).toBeInTheDocument();
    expect(updateUser).not.toHaveBeenCalled();
  });

  it("rejects mismatched passwords", async () => {
    const user = userEvent.setup();
    renderPage();
    await user.type(await screen.findByLabelText("New password"), "longenough1");
    await user.type(screen.getByLabelText("Confirm new password"), "longenough2");
    await user.click(screen.getByRole("button", { name: "Change password" }));
    expect(await screen.findByText("Passwords do not match")).toBeInTheDocument();
    expect(updateUser).not.toHaveBeenCalled();
  });

  it("changes the password through Supabase Auth and clears the fields", async () => {
    const user = userEvent.setup();
    renderPage();
    await user.type(await screen.findByLabelText("New password"), "longenough1");
    await user.type(screen.getByLabelText("Confirm new password"), "longenough1");
    await user.click(screen.getByRole("button", { name: "Change password" }));
    expect(await screen.findByText("Password updated.")).toBeInTheDocument();
    expect(updateUser).toHaveBeenCalledWith({ password: "longenough1" });
    expect(screen.getByLabelText("New password")).toHaveValue("");
    expect(updateMe).not.toHaveBeenCalled();
  });

  it("asks for an emailed code when Supabase requires reauthentication", async () => {
    const user = userEvent.setup();
    updateUser
      .mockResolvedValueOnce({ data: {}, error: { code: "reauthentication_needed", message: "x" } })
      .mockResolvedValueOnce({ data: {}, error: null });
    renderPage();
    await user.type(await screen.findByLabelText("New password"), "longenough1");
    await user.type(screen.getByLabelText("Confirm new password"), "longenough1");
    await user.click(screen.getByRole("button", { name: "Change password" }));

    expect(reauthenticate).toHaveBeenCalledTimes(1);
    await user.type(await screen.findByLabelText("Verification code"), "123456");
    await user.click(screen.getByRole("button", { name: "Confirm code" }));

    expect(await screen.findByText("Password updated.")).toBeInTheDocument();
    expect(updateUser).toHaveBeenLastCalledWith({ password: "longenough1", nonce: "123456" });
  });

  it("shows the Supabase reason when the password is rejected", async () => {
    const user = userEvent.setup();
    updateUser.mockResolvedValue({
      data: {},
      error: { code: "same_password", message: "New password should be different." },
    });
    renderPage();
    await user.type(await screen.findByLabelText("New password"), "longenough1");
    await user.type(screen.getByLabelText("Confirm new password"), "longenough1");
    await user.click(screen.getByRole("button", { name: "Change password" }));
    expect(await screen.findByText("New password should be different.")).toBeInTheDocument();
  });
});
