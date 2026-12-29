import { NextRequest } from "next/server";
import { afterEach, describe, expect, it, vi } from "vitest";

const exchangeCodeForSession = vi.hoisted(() => vi.fn());

vi.mock("@/lib/supabase/server", () => ({
  createClient: async () => ({ auth: { exchangeCodeForSession } }),
}));

import { GET } from "@/app/auth/callback/route";

function callback(next: string) {
  const url = new URL("https://0.0.0.0:3000/auth/callback");
  url.searchParams.set("code", "c-1");
  url.searchParams.set("next", next);
  return GET(new NextRequest(url));
}

describe("auth callback", () => {
  afterEach(() => vi.clearAllMocks());

  // SCRUM-93: request.url carries the container's address behind the proxy.
  it("sends a password reset to the form, relative to the public address", async () => {
    exchangeCodeForSession.mockResolvedValue({ error: null });
    const res = await callback("/auth/reset-password");
    expect(res.status).toBe(307);
    expect(res.headers.get("location")).toBe("/auth/reset-password");
  });

  it("returns to sign-in with a reason when the link cannot be used", async () => {
    exchangeCodeForSession.mockResolvedValue({ error: new Error("expired") });
    const res = await callback("/auth/reset-password");
    expect(res.headers.get("location")).toBe("/auth/login?error=auth_callback_failed");
  });

  it("returns a confirmed invitee to the accept page", async () => {
    exchangeCodeForSession.mockResolvedValue({ error: null });
    const res = await callback("/auth/accept-invite?token=abc");
    expect(res.headers.get("location")).toBe("/auth/accept-invite?token=abc");
  });

  it.each(["//evil.example", "/\\evil.example", "https://evil.example"])(
    "never redirects off-site for next=%s",
    async (next) => {
      exchangeCodeForSession.mockResolvedValue({ error: null });
      const res = await callback(next);
      expect(res.headers.get("location")).toBe("/app");
    },
  );
});
