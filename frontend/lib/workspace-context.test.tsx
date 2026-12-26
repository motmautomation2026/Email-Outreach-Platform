import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const { listWorkspaces, auth } = vi.hoisted(() => ({
  listWorkspaces: vi.fn(),
  auth: { getSession: vi.fn(), signOut: vi.fn() },
}));
vi.mock("@/lib/workspaces-api", () => ({ listWorkspaces }));
vi.mock("@supabase/ssr", () => ({ createBrowserClient: () => ({ auth }) }));

import { signOutCurrentBrowser } from "@/lib/supabase/client";
import { useWorkspace, WorkspaceProvider } from "@/lib/workspace-context";
import { readCachedWorkspaces, writeCachedWorkspaces } from "@/lib/workspaces-cache";
import type { WorkspaceListItem } from "@/types/domain";

const workspace = (id: string, role = "OWNER") =>
  ({ workspace_id: id, name: id, role_code: role }) as unknown as WorkspaceListItem;

function Probe() {
  const { activeWorkspace, isLoading } = useWorkspace();
  return (
    <p>{isLoading ? "loading" : `${activeWorkspace?.workspace_id} ${activeWorkspace?.role_code}`}</p>
  );
}

function renderProvider() {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <WorkspaceProvider>
        <Probe />
      </WorkspaceProvider>
    </QueryClientProvider>,
  );
}

describe("WorkspaceProvider's cached workspace list", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    window.localStorage.clear();
    auth.getSession.mockResolvedValue({ data: { session: { user: { id: "user-1" } } } });
    auth.signOut.mockResolvedValue({ error: null });
  });

  it("starts from the last visit's list and takes the server's answer when it comes", async () => {
    writeCachedWorkspaces("user-1", [workspace("ws-1", "OWNER")]);
    let answer: (list: WorkspaceListItem[]) => void = () => {};
    listWorkspaces.mockReturnValue(new Promise((resolve) => (answer = resolve)));
    renderProvider();
    expect(await screen.findByText("ws-1 OWNER")).toBeInTheDocument();

    answer([workspace("ws-1", "VIEWER")]);
    expect(await screen.findByText("ws-1 VIEWER")).toBeInTheDocument();
    expect(readCachedWorkspaces("user-1")).toEqual([workspace("ws-1", "VIEWER")]);
  });

  it("never shows another account's workspaces", async () => {
    writeCachedWorkspaces("user-2", [workspace("ws-2")]);
    listWorkspaces.mockReturnValue(new Promise(() => {}));
    renderProvider();
    await waitFor(() => expect(auth.getSession).toHaveBeenCalled());
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(screen.getByText("loading")).toBeInTheDocument();
  });

  it("forgets the list on sign-out, and when the user has no workspace left", async () => {
    writeCachedWorkspaces("user-1", [workspace("ws-1")]);
    await signOutCurrentBrowser();
    expect(readCachedWorkspaces("user-1")).toBeNull();

    writeCachedWorkspaces("user-1", [workspace("ws-1")]);
    writeCachedWorkspaces("user-1", []);
    expect(readCachedWorkspaces("user-1")).toBeNull();
  });
});
