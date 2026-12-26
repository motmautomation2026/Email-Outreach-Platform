import type { WorkspaceListItem } from "@/types/domain";

// The workspace list of the last visit. Nothing in the app can load before that list,
// so a full page load starts from this copy while the real one is fetched (I-108).
// Display only: the server checks membership and role on every request.
const STORAGE_KEY = "workspaces-cache";

export function readCachedWorkspaces(userId: string): WorkspaceListItem[] | null {
  try {
    const cached = JSON.parse(window.localStorage.getItem(STORAGE_KEY) ?? "null");
    // Another account on this browser must never see this one's workspaces.
    return cached?.userId === userId && Array.isArray(cached.workspaces)
      ? cached.workspaces
      : null;
  } catch {
    return null;
  }
}

export function writeCachedWorkspaces(userId: string, workspaces: WorkspaceListItem[]) {
  try {
    if (workspaces.length === 0) window.localStorage.removeItem(STORAGE_KEY);
    else window.localStorage.setItem(STORAGE_KEY, JSON.stringify({ userId, workspaces }));
  } catch {
    // Storage disabled: the next page load just waits for the list.
  }
}

export function clearCachedWorkspaces() {
  try {
    window.localStorage.removeItem(STORAGE_KEY);
  } catch {
    // Storage disabled: nothing was cached.
  }
}
