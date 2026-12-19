"use client";

import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { SheetSyncDialog } from "@/components/campaigns/sheet-sync-dialog";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Card, CardHeader } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { useToast } from "@/components/ui/toast";
import { formatDateTime } from "@/lib/format";
import { canDraftCampaign } from "@/lib/permissions";
import {
  SHEET_SYNC_CAMPAIGN_STATUSES,
  type SheetSyncState,
  getSheetSync,
  saveSheetSync,
  sheetSyncErrorText,
  sheetSyncQueryKey,
  sheetSyncRequestError,
  stopSheetSync,
  syncSheetNow,
} from "@/lib/sheet-sync-api";
import { useWorkspace } from "@/lib/workspace-context";

const STATUS_TEXT: Record<string, string> = {
  ACTIVE: "Syncing every 15 minutes",
  ERROR: "Sync failed",
  NEEDS_MAPPING: "Needs a new column mapping",
  STOPPED: "Sync stopped",
  PAUSED: "Sync paused",
};

/** The campaign Overview's "Google Sheet" card (ADR-0024). VIEWERs see it read-only. */
export function SheetSyncCard({ campaign }: { campaign: { id: string; status: string } }) {
  const { activeWorkspaceId, activeWorkspace } = useWorkspace();
  const queryClient = useQueryClient();
  const { toast } = useToast();
  const [dialogOpen, setDialogOpen] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);
  const key = sheetSyncQueryKey(activeWorkspaceId, campaign.id);
  const canAct =
    canDraftCampaign(activeWorkspace?.role_code) &&
    SHEET_SYNC_CAMPAIGN_STATUSES.has(campaign.status);
  // DRAFT/SCHEDULED campaigns have nothing to sync; an archived one shows its stopped sync.
  const shown = SHEET_SYNC_CAMPAIGN_STATUSES.has(campaign.status) || campaign.status === "ARCHIVED";

  const query = useQuery({
    queryKey: key,
    queryFn: () => getSheetSync(activeWorkspaceId as string, campaign.id),
    enabled: Boolean(shown && activeWorkspaceId),
    // Poll while a run is in progress or the first one is still to come.
    refetchInterval: (q) => {
      const sync = (q.state.data as SheetSyncState | undefined)?.sync;
      return sync && (sync.syncing || (sync.status === "ACTIVE" && !sync.last_synced_at))
        ? 4000
        : false;
    },
  });
  const state = query.data;
  const sync = state?.sync ?? null;
  const email = state?.service_account_email;

  function action(run: () => Promise<SheetSyncState>, done: string) {
    return {
      mutationFn: run,
      onSuccess: (result: SheetSyncState) => {
        setActionError(null);
        queryClient.setQueryData(key, result);
        toast(done);
      },
      onError: (err: unknown) => setActionError(sheetSyncRequestError(err, email, sync?.tab_name)),
    };
  }
  const ws = activeWorkspaceId as string;
  const syncNow = useMutation(action(() => syncSheetNow(ws, campaign.id), "Sync started"));
  const stop = useMutation(action(() => stopSheetSync(ws, campaign.id), "Sheet sync stopped"));
  // Resume re-saves the same sheet and mapping: the server re-validates both first.
  const resume = useMutation(
    action(
      () =>
        saveSheetSync(ws, campaign.id, {
          spreadsheet: sync?.spreadsheet_id ?? "",
          tab_name: sync?.tab_name ?? "",
          column_mapping: sync?.column_mapping ?? {},
        }),
      "Sheet sync resumed",
    ),
  );

  if (!shown) return null;
  if (query.isLoading) return <Skeleton className="h-32 w-full rounded-xl" />;
  if (query.isError || !state) return null;
  if (!state.sync && !canAct) return null;

  const busy = syncNow.isPending || stop.isPending || resume.isPending;
  const status = sync?.status;
  const errorText =
    sync && (status === "ERROR" || status === "NEEDS_MAPPING")
      ? sheetSyncErrorText(sync.last_error_code, sync.last_error_message, email, sync.tab_name)
      : null;

  return (
    <Card>
      <CardHeader
        title="Google Sheet"
        description={
          sync
            ? sync.syncing
              ? "Syncing now…"
              : STATUS_TEXT[sync.status]
            : "Copy this campaign's leads and results into a Google Sheet."
        }
      />
      <div className="mt-4 space-y-3 text-sm">
        {actionError && <Alert variant="error">{actionError}</Alert>}
        {!state.configured && (
          <Alert variant="info">Google Sheets sync isn&apos;t set up yet. Contact your admin.</Alert>
        )}
        {errorText && (
          <Alert variant={status === "NEEDS_MAPPING" ? "warning" : "error"}>{errorText}</Alert>
        )}
        {sync && (
          <dl className="divide-y divide-slate-100">
            <div className="flex gap-4 py-2">
              <dt className="w-32 shrink-0 text-slate-500">Tab</dt>
              <dd className="text-slate-900">{sync.tab_name}</dd>
            </div>
            <div className="flex gap-4 py-2">
              <dt className="w-32 shrink-0 text-slate-500">Last synced</dt>
              <dd className="text-slate-900">
                {sync.last_synced_at ? formatDateTime(sync.last_synced_at) : "Not yet"}
              </dd>
            </div>
            <div className="flex gap-4 py-2">
              <dt className="w-32 shrink-0 text-slate-500">Rows</dt>
              <dd className="text-slate-900">{sync.last_row_count}</dd>
            </div>
          </dl>
        )}
        {canAct && state.configured && (
          <div className="flex flex-wrap gap-2">
            {!sync && (
              <Button size="sm" onClick={() => setDialogOpen(true)}>
                Set up sync
              </Button>
            )}
            {(status === "ACTIVE" || status === "ERROR") && (
              <Button size="sm" disabled={busy || sync?.syncing} onClick={() => syncNow.mutate()}>
                Sync now
              </Button>
            )}
            {sync && (
              <Button size="sm" variant="outline" onClick={() => setDialogOpen(true)}>
                Edit mapping
              </Button>
            )}
            {sync && status !== "STOPPED" && (
              <Button size="sm" variant="outline" disabled={busy} onClick={() => stop.mutate()}>
                Stop
              </Button>
            )}
            {status === "STOPPED" && (
              <Button size="sm" disabled={busy} loading={resume.isPending} onClick={() => resume.mutate()}>
                Resume
              </Button>
            )}
          </div>
        )}
      </div>
      {dialogOpen && (
        <SheetSyncDialog
          open
          onClose={() => setDialogOpen(false)}
          campaignId={campaign.id}
          state={state}
        />
      )}
    </Card>
  );
}
