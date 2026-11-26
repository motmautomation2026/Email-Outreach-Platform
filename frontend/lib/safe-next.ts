/**
 * Returns `next` only if it is a same-origin relative path, else `fallback`.
 * Shared by login, signup and the auth callback so a crafted `?next=` can never
 * become an open redirect: must start with "/" but not "//" or "/\", and must
 * contain no control characters (browsers strip tabs/newlines, which could
 * otherwise turn "/\t/evil" into "//evil").
 */
export function safeNextPath(
  next: string | null | undefined,
  fallback = "/app",
): string {
  if (
    !next ||
    !next.startsWith("/") ||
    next.startsWith("//") ||
    next.startsWith("/\\") ||
    /[\u0000-\u001f\u007f]/.test(next)
  ) {
    return fallback;
  }
  return next;
}
