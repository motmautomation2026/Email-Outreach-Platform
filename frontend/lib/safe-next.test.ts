import { describe, expect, it } from "vitest";

import { safeNextPath } from "@/lib/safe-next";

describe("safeNextPath", () => {
  it.each(["/auth/accept-invite?token=abc", "/app", "/auth/reset-password"])(
    "accepts same-origin path %s",
    (next) => {
      expect(safeNextPath(next)).toBe(next);
    },
  );

  it.each([
    "https://evil.example",
    "//evil.example",
    "/\\evil.example",
    "javascript:alert(1)",
    "",
    "/app\nhttps://evil.example",
    "/\tevil",
    "app",
  ])("rejects %j and falls back to /app", (next) => {
    expect(safeNextPath(next)).toBe("/app");
  });

  it("falls back to /app for null or undefined", () => {
    expect(safeNextPath(null)).toBe("/app");
    expect(safeNextPath(undefined)).toBe("/app");
  });
});
