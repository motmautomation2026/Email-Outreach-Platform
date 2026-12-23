// Build-time flags (NEXT_PUBLIC_* is inlined by Next.js). Read at call time so
// tests can switch them.

// I-100 / ADR-0029: the document email editor. Off unless exactly "true".
export function newEmailEditorEnabled(): boolean {
  return process.env.NEXT_PUBLIC_NEW_EMAIL_EDITOR === "true";
}
