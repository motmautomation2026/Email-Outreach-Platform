"use client";

import { createContext, useContext, useEffect, useMemo, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";

import { isRetryableError } from "@/lib/errors";
import { createClient } from "@/lib/supabase/client";
import { listWorkspaces } from "@/lib/workspaces-api";
import { readCachedWorkspaces, writeCachedWorkspaces } from "@/lib/workspaces-cache";
import type { WorkspaceListItem } from "@/types/domain";

const STORAGE_KEY = "active-workspace-id";

type WorkspaceContextValue = {
  workspaces: WorkspaceListItem[];
  activeWorkspaceId: string | null;
  activeWorkspace: WorkspaceListItem | null;
  isLoading: boolean;
  error: Error | null;
  switchWorkspace: (workspaceId: string) => void;
};

const WorkspaceContext = createContext<WorkspaceContextValue | null>(null);

function readStoredWorkspaceId(): string | null {
  try {
    return window.localStorage.getItem(STORAGE_KEY);
  } catch {
    return null;
  }
}

function writeStoredWorkspaceId(workspaceId: string): void {
  try {
    window.localStorage.setItem(STORAGE_KEY, workspaceId);
  } catch {
    // Private browsing / storage disabled: active workspace just won't
    // persist across reloads, which is a preference, not a security issue.
  }
}

export async function signedInUserId(): Promise<string | null> {
  const { data } = await createClient().auth.getSession();
  return data.session?.user.id ?? null;
}

async function fetchWorkspaces(): Promise<WorkspaceListItem[]> {
  const workspaces = await listWorkspaces();
  const userId = await signedInUserId();
  if (userId) writeCachedWorkspaces(userId, workspaces);
  return workspaces;
}

export function WorkspaceProvider({ children }: { children: React.ReactNode }) {
  const queryClient = useQueryClient();
  const [activeWorkspaceId, setActiveWorkspaceIdState] = useState<string | null>(
    null,
  );

  const { data: workspaces = [], error, isLoading } = useQuery({
    queryKey: ["workspaces"],
    queryFn: fetchWorkspaces,
    // Everything in the app waits on this list, so ride out a brief backend or
    // database stall (on top of the API client's own quick read retries) rather
    // than dropping straight to the error screen. A 4xx is a real answer (e.g.
    // an expired session) and is never retried.
    retry: (failureCount, err) => failureCount < 2 && isRetryableError(err),
    retryDelay: (attempt) => Math.min(1000 * 2 ** attempt, 5000),
  });

  // Start from the last visit's list; the fetch above is already running and replaces it.
  useEffect(() => {
    void signedInUserId().then((userId) => {
      const cached = userId ? readCachedWorkspaces(userId) : null;
      if (cached) {
        queryClient.setQueryData<WorkspaceListItem[]>(
          ["workspaces"],
          (current) => current ?? cached,
          { updatedAt: 0 },
        );
      }
    });
  }, [queryClient]);

  useEffect(() => {
    if (isLoading) return;
    const stored = readStoredWorkspaceId();
    // The stored id is only ever a preference: re-validate it against the
    // authoritative membership list on every load and drop it if stale.
    const validStored =
      stored && workspaces.some((w) => w.workspace_id === stored) ? stored : null;
    setActiveWorkspaceIdState(validStored ?? workspaces[0]?.workspace_id ?? null);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [isLoading, workspaces.map((w) => w.workspace_id).join(",")]);

  function switchWorkspace(workspaceId: string) {
    setActiveWorkspaceIdState(workspaceId);
    writeStoredWorkspaceId(workspaceId);
    // Never let a previous workspace's cached data leak into the new one,
    // and never carry a foreign resource id across the switch either --
    // callers navigate to a fresh route (e.g. /app/dashboard) on switch.
    queryClient.removeQueries({
      predicate: (query) =>
        Array.isArray(query.queryKey) && query.queryKey[0] === "workspace",
    });
  }

  const activeWorkspace = useMemo(
    () => workspaces.find((w) => w.workspace_id === activeWorkspaceId) ?? null,
    [workspaces, activeWorkspaceId],
  );

  return (
    <WorkspaceContext.Provider
      value={{
        workspaces,
        activeWorkspaceId,
        activeWorkspace,
        isLoading,
        error,
        switchWorkspace,
      }}
    >
      {children}
    </WorkspaceContext.Provider>
  );
}

export function useWorkspace(): WorkspaceContextValue {
  const ctx = useContext(WorkspaceContext);
  if (!ctx) {
    throw new Error("useWorkspace must be used within a WorkspaceProvider");
  }
  return ctx;
}
