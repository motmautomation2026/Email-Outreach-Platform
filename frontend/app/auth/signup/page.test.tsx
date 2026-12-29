import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

const { signUp, replace, refresh } = vi.hoisted(() => ({
  signUp: vi.fn(),
  replace: vi.fn(),
  refresh: vi.fn(),
}));

let mockNext: string | null = null;

vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace, refresh }),
  useSearchParams: () => ({
    get: (key: string) => (key === "next" ? mockNext : null),
  }),
}));

vi.mock("@/lib/supabase/client", () => ({
  createClient: () => ({ auth: { signUp } }),
}));

import SignupPage from "@/app/auth/signup/page";

describe("SignupPage", () => {
  afterEach(() => {
    vi.clearAllMocks();
    mockNext = null;
  });

  async function submitValidSignup() {
    const user = userEvent.setup();
    render(<SignupPage />);
    await user.type(screen.getByLabelText(/email/i), "invitee@example.com");
    await user.type(screen.getByLabelText(/^password/i), "longenoughpassword");
    await user.click(screen.getByRole("button", { name: /sign up/i }));
  }

  it("passes a safe next into the email-confirmation redirect", async () => {
    mockNext = "/auth/accept-invite?token=abc";
    signUp.mockResolvedValue({ data: { session: null }, error: null });
    await submitValidSignup();

    await waitFor(() => expect(signUp).toHaveBeenCalled());
    expect(signUp.mock.calls[0][0].options.emailRedirectTo).toBe(
      `${window.location.origin}/auth/callback?next=${encodeURIComponent(
        "/auth/accept-invite?token=abc",
      )}`,
    );
    expect(await screen.findByText(/check your email/i)).toBeInTheDocument();
  });

  it("drops an unsafe next from the confirmation redirect", async () => {
    mockNext = "//evil.example";
    signUp.mockResolvedValue({ data: { session: null }, error: null });
    await submitValidSignup();

    await waitFor(() => expect(signUp).toHaveBeenCalled());
    expect(signUp.mock.calls[0][0].options.emailRedirectTo).toBe(
      `${window.location.origin}/auth/callback?next=${encodeURIComponent("/app")}`,
    );
  });

  it("goes straight to next when signup signs the user in without confirmation", async () => {
    mockNext = "/auth/accept-invite?token=abc";
    signUp.mockResolvedValue({
      data: { session: { access_token: "t" } },
      error: null,
    });
    await submitValidSignup();

    await waitFor(() =>
      expect(replace).toHaveBeenCalledWith("/auth/accept-invite?token=abc"),
    );
  });

  it("keeps next on the Sign in link", async () => {
    mockNext = "/auth/accept-invite?token=abc";
    render(<SignupPage />);
    expect(await screen.findByRole("link", { name: /sign in/i })).toHaveAttribute(
      "href",
      `/auth/login?next=${encodeURIComponent("/auth/accept-invite?token=abc")}`,
    );
  });

  it("rejects a short password before calling Supabase", async () => {
    const user = userEvent.setup();
    render(<SignupPage />);

    await user.type(screen.getByLabelText(/email/i), "user@example.com");
    await user.type(screen.getByLabelText(/^password/i), "short");
    await user.click(screen.getByRole("button", { name: /sign up/i }));

    expect(
      await screen.findByText("Password must be at least 8 characters"),
    ).toBeInTheDocument();
    expect(signUp).not.toHaveBeenCalled();
  });

  it("shows the same generic success message whether or not the account already exists", async () => {
    signUp.mockResolvedValue({ error: null });
    const user = userEvent.setup();
    render(<SignupPage />);

    await user.type(screen.getByLabelText(/email/i), "existing@example.com");
    await user.type(screen.getByLabelText(/^password/i), "longenoughpassword");
    await user.click(screen.getByRole("button", { name: /sign up/i }));

    expect(await screen.findByText(/check your email/i)).toBeInTheDocument();
  });

  it("shows a generic error banner on provider failure without leaking details", async () => {
    signUp.mockResolvedValue({ error: { message: "duplicate key value violates ..." } });
    const user = userEvent.setup();
    render(<SignupPage />);

    await user.type(screen.getByLabelText(/email/i), "user@example.com");
    await user.type(screen.getByLabelText(/^password/i), "longenoughpassword");
    await user.click(screen.getByRole("button", { name: /sign up/i }));

    expect(
      await screen.findByText("We couldn't create your account. Please try again."),
    ).toBeInTheDocument();
    expect(screen.queryByText(/duplicate key/i)).not.toBeInTheDocument();
  });
});
