import { NextRequest } from "next/server";
import { afterEach, describe, expect, it, vi } from "vitest";

const exchangeCodeForSession = vi.hoisted(() => vi.fn());

vi.mock("@/lib/supabase/server", () => ({
  createClient: async () => ({ auth: { exchangeCodeForSession } }),
}));

import { GET } from "@/app/auth/callback/route";

function callback(next: string) {
  const url = new URL("https://app.example.com/auth/callback");
  url.searchParams.set("code", "c-1");
  url.searchParams.set("next", next);
  return GET(new NextRequest(url));
}

describe("auth callback", () => {
  afterEach(() => vi.clearAllMocks());

  it("returns a confirmed invitee to the accept page", async () => {
    exchangeCodeForSession.mockResolvedValue({ error: null });
    const res = await callback("/auth/accept-invite?token=abc");
    expect(res.headers.get("location")).toBe(
      "https://app.example.com/auth/accept-invite?token=abc",
    );
  });

  it.each(["//evil.example", "/\\evil.example", "https://evil.example"])(
    "never redirects off-site for next=%s",
    async (next) => {
      exchangeCodeForSession.mockResolvedValue({ error: null });
      const res = await callback(next);
      expect(res.headers.get("location")).toBe("https://app.example.com/app");
    },
  );
});
