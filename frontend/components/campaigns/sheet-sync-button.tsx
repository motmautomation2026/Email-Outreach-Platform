"use client";

import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Sheet } from "lucide-react";

import { SheetSyncDialog } from "@/components/campaigns/sheet-sync-dialog";
import { Button } from "@/components/ui/button";
import { canDraftCampaign } from "@/lib/permissions";
import {
  SHEET_SYNC_CAMPAIGN_STATUSES,
  getSheetSync,
  sheetSyncQueryKey,
} from "@/lib/sheet-sync-api";
import { useWorkspace } from "@/lib/workspace-context";

/** "Sync to Google Sheet" in the campaign top bar: MEMBER+ on a RUNNING, PAUSED or
 * COMPLETED campaign (ADR-0024). UX only; the server enforces both rules. */
export function SheetSyncButton({ campaign }: { campaign: { id: string; status: string } }) {
  const { activeWorkspaceId, activeWorkspace } = useWorkspace();
  const [open, setOpen] = useState(false);
  const visible =
    canDraftCampaign(activeWorkspace?.role_code) &&
    SHEET_SYNC_CAMPAIGN_STATUSES.has(campaign.status);

  const state = useQuery({
    queryKey: sheetSyncQueryKey(activeWorkspaceId, campaign.id),
    queryFn: () => getSheetSync(activeWorkspaceId as string, campaign.id),
    enabled: Boolean(visible && activeWorkspaceId),
  });

  if (!visible) return null;
  return (
    <>
      <Button variant="outline" size="sm" onClick={() => setOpen(true)}>
        <Sheet className="h-4 w-4" aria-hidden="true" />
        Sync to Google Sheet
      </Button>
      {open && (
        <SheetSyncDialog
          open
          onClose={() => setOpen(false)}
          campaignId={campaign.id}
          state={state.data}
        />
      )}
    </>
  );
}
