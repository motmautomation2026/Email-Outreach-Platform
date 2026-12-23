// Build-time flags (NEXT_PUBLIC_* is inlined by Next.js). Read at call time so
// tests can switch them.

// Chrome, Edge, Brave, Opera (every Chromium browser on desktop and Android).
// User-Agent Client Hints name "Chromium" among the brands; where they are
// missing (non-secure pages, older versions) the user agent says "Chrome/".
// Firefox, Safari and every iOS browser (WebKit, "CriOS") are not Chromium.
export function isChromiumBrowser(nav: Navigator | undefined = typeof navigator === "undefined" ? undefined : navigator): boolean {
  if (!nav) return false;
  const brands = (nav as Navigator & { userAgentData?: { brands?: { brand: string }[] } }).userAgentData?.brands;
  if (brands?.some((b) => b.brand === "Chromium")) return true;
  return /\bChrome\/\d/.test(nav.userAgent) && !/\b(CriOS|FxiOS|EdgiOS)\//.test(nav.userAgent);
}

// I-100 / ADR-0029: the document email editor. Off unless exactly "true", and
// only in Chromium browsers: in Firefox the first opened body takes no typing
// and in Safari typing is not seen at all in the script-less frame (I-101), so
// those keep the existing editor without a message.
export function newEmailEditorEnabled(): boolean {
  return process.env.NEXT_PUBLIC_NEW_EMAIL_EDITOR === "true" && isChromiumBrowser();
}
