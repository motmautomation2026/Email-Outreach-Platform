// I-100: the document editor shows only with the flag on, in a Chromium browser.
import { afterEach, describe, expect, it, vi } from "vitest";

import { isChromiumBrowser, newEmailEditorEnabled } from "@/lib/feature-flags";

const UA = {
  chrome: "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
  edge: "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0",
  opera: "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 OPR/116.0.0.0",
  firefox: "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) Gecko/20100101 Firefox/133.0",
  safari: "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.1 Safari/605.1.15",
  // Chrome on iOS is WebKit underneath.
  chromeIos: "Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) CriOS/131.0.6778.73 Mobile/15E148 Safari/604.1",
};
const nav = (userAgent: string, brands?: string[]) =>
  ({ userAgent, userAgentData: brands ? { brands: brands.map((brand) => ({ brand, version: "131" })) } : undefined }) as unknown as Navigator;

describe("isChromiumBrowser", () => {
  it("is true for Chrome, Edge, Brave and Opera", () => {
    expect(isChromiumBrowser(nav(UA.chrome))).toBe(true);
    expect(isChromiumBrowser(nav(UA.edge))).toBe(true);
    expect(isChromiumBrowser(nav(UA.opera))).toBe(true);
    // Brave's user agent is Chrome's; its brands name Chromium.
    expect(isChromiumBrowser(nav(UA.chrome, ["Brave", "Chromium", "Not_A Brand"]))).toBe(true);
    expect(isChromiumBrowser(nav("", ["Chromium", "Microsoft Edge"]))).toBe(true);
  });

  it("is false for Firefox, Safari and Chrome on iOS", () => {
    expect(isChromiumBrowser(nav(UA.firefox))).toBe(false);
    expect(isChromiumBrowser(nav(UA.safari))).toBe(false);
    expect(isChromiumBrowser(nav(UA.chromeIos))).toBe(false);
    expect(isChromiumBrowser(undefined)).toBe(false);
  });
});

describe("newEmailEditorEnabled", () => {
  afterEach(() => {
    vi.unstubAllEnvs();
    vi.restoreAllMocks();
  });

  it("is off unless NEXT_PUBLIC_NEW_EMAIL_EDITOR is 'true'", () => {
    vi.spyOn(navigator, "userAgent", "get").mockReturnValue(UA.chrome);
    vi.stubEnv("NEXT_PUBLIC_NEW_EMAIL_EDITOR", "");
    expect(newEmailEditorEnabled()).toBe(false);
    vi.stubEnv("NEXT_PUBLIC_NEW_EMAIL_EDITOR", "1");
    expect(newEmailEditorEnabled()).toBe(false);
    vi.stubEnv("NEXT_PUBLIC_NEW_EMAIL_EDITOR", "true");
    expect(newEmailEditorEnabled()).toBe(true);
  });

  it("stays off in Firefox and Safari with the flag on", () => {
    vi.stubEnv("NEXT_PUBLIC_NEW_EMAIL_EDITOR", "true");
    vi.spyOn(navigator, "userAgent", "get").mockReturnValue(UA.firefox);
    expect(newEmailEditorEnabled()).toBe(false);
    vi.spyOn(navigator, "userAgent", "get").mockReturnValue(UA.safari);
    expect(newEmailEditorEnabled()).toBe(false);
  });
});
