import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

const {
  clearLocalAuthSession,
  getSession,
  push,
  refresh,
  replace,
  signInWithPassword,
} = vi.hoisted(() => ({
  clearLocalAuthSession: vi.fn(),
  getSession: vi.fn(),
  push: vi.fn(),
  refresh: vi.fn(),
  replace: vi.fn(),
  signInWithPassword: vi.fn(),
}));

let mockNext: string | null = null;

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push, replace, refresh }),
  useSearchParams: () => ({
    get: (key: string) => (key === "next" ? mockNext : null),
  }),
}));

vi.mock("@/lib/supabase/client", () => ({
  clearLocalAuthSession,
  createClient: () => ({ auth: { signInWithPassword, getSession } }),
}));

import LoginPage from "@/app/auth/login/page";

describe("LoginPage", () => {
  afterEach(() => {
    vi.clearAllMocks();
    mockNext = null;
  });

  async function signInSuccessfully() {
    signInWithPassword.mockResolvedValue({
      data: { session: { access_token: "token" } },
      error: null,
    });
    getSession.mockResolvedValue({
      data: { session: { access_token: "token" } },
    });
    const user = userEvent.setup();
    render(<LoginPage />);
    await user.type(screen.getByLabelText(/email/i), "user@example.com");
    await user.type(screen.getByLabelText(/^password/i), "correct-password");
    await user.click(screen.getByRole("button", { name: /sign in/i }));
  }

  it("returns to a safe next path after sign in (invitee back to the invite)", async () => {
    mockNext = "/auth/accept-invite?token=abc";
    await signInSuccessfully();
    await waitFor(() =>
      expect(replace).toHaveBeenCalledWith("/auth/accept-invite?token=abc"),
    );
  });

  it.each(["https://evil.example", "//evil.example", "/\\evil.example"])(
    "ignores unsafe next %s and goes to /app",
    async (next) => {
      mockNext = next;
      await signInSuccessfully();
      await waitFor(() => expect(replace).toHaveBeenCalledWith("/app"));
    },
  );

  it("keeps next on the Sign up link", async () => {
    mockNext = "/auth/accept-invite?token=abc";
    render(<LoginPage />);
    expect(await screen.findByRole("link", { name: /sign up/i })).toHaveAttribute(
      "href",
      `/auth/signup?next=${encodeURIComponent("/auth/accept-invite?token=abc")}`,
    );
  });

  it("shows validation errors instead of submitting an empty form", async () => {
    const user = userEvent.setup();
    render(<LoginPage />);

    await user.click(screen.getByRole("button", { name: /sign in/i }));

    expect(await screen.findByText("Email is required")).toBeInTheDocument();
    expect(signInWithPassword).not.toHaveBeenCalled();
  });

  it("shows a generic invalid-credentials error and never leaks the raw provider error", async () => {
    signInWithPassword.mockResolvedValue({
      error: { status: 400, message: "Invalid login credentials: user not found" },
    });
    const user = userEvent.setup();
    render(<LoginPage />);

    await user.type(screen.getByLabelText(/email/i), "user@example.com");
    await user.type(screen.getByLabelText(/^password/i), "wrong-password");
    await user.click(screen.getByRole("button", { name: /sign in/i }));

    expect(await screen.findByText("Invalid email or password.")).toBeInTheDocument();
    expect(screen.queryByText(/user not found/i)).not.toBeInTheDocument();
    expect(push).not.toHaveBeenCalled();
    expect(replace).not.toHaveBeenCalled();
  });

  it("navigates to /app on successful sign in", async () => {
    signInWithPassword.mockResolvedValue({
      data: { session: { access_token: "token" } },
      error: null,
    });
    getSession.mockResolvedValue({
      data: { session: { access_token: "token" } },
    });
    const user = userEvent.setup();
    render(<LoginPage />);

    await user.type(screen.getByLabelText(/email/i), "user@example.com");
    await user.type(screen.getByLabelText(/^password/i), "correct-password");
    await user.click(screen.getByRole("button", { name: /sign in/i }));

    await waitFor(() => expect(replace).toHaveBeenCalledWith("/app"));
    expect(refresh).toHaveBeenCalled();
  });

  it("does not enter the app when Supabase fails to persist the session", async () => {
    signInWithPassword.mockResolvedValue({
      data: { session: { access_token: "token" } },
      error: null,
    });
    getSession.mockResolvedValue({ data: { session: null } });
    const user = userEvent.setup();
    render(<LoginPage />);

    await user.type(screen.getByLabelText(/email/i), "user@example.com");
    await user.type(screen.getByLabelText(/^password/i), "correct-password");
    await user.click(screen.getByRole("button", { name: /sign in/i }));

    expect(
      await screen.findByText("Sign in did not persist a browser session. Please try again."),
    ).toBeInTheDocument();
    expect(clearLocalAuthSession).toHaveBeenCalled();
    expect(replace).not.toHaveBeenCalled();
  });
});
