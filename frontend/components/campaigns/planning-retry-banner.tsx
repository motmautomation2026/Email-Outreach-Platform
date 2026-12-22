"use client";

import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { RotateCcw } from "lucide-react";

import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { useToast } from "@/components/ui/toast";
import { getCampaignPlanning, retryCampaignPlanning } from "@/lib/campaigns-api";
import { errorMessage } from "@/lib/errors";
import { canExecuteCampaign } from "@/lib/permissions";
import { useWorkspace } from "@/lib/workspace-context";
import type { CampaignDetail } from "@/types/domain";

type Props = { campaign: Pick<CampaignDetail, "id" | "status"> };

/**
 * Shown on every campaign tab while a preparation step (enrolling leads,
 * preparing the first emails) has FAILED, with the stored reason and a retry
 * (ADR-0026). The server re-runs every failed step and re-checks the
 * permission; until the worker picks the retry up the button stays disabled.
 */
export function PlanningRetryBanner({ campaign }: Props) {
  const { activeWorkspaceId, activeWorkspace } = useWorkspace();
  const mayExecute = canExecuteCampaign(activeWorkspace?.role_code);
  const queryClient = useQueryClient();
  const { toast } = useToast();
  const [waiting, setWaiting] = useState(false);
  const activated = campaign.status !== "DRAFT" && campaign.status !== "ARCHIVED";

  const planningKey = ["workspace", activeWorkspaceId, "campaigns", campaign.id, "planning"];
  const planningQuery = useQuery({
    queryKey: planningKey,
    queryFn: () => getCampaignPlanning(activeWorkspaceId!, campaign.id),
    enabled: Boolean(activeWorkspaceId && activated),
    // After a retry, follow the worker until the failed steps are picked up.
    refetchInterval: waiting ? 3000 : false,
  });

  const failedJobs = planningQuery.data?.failed_jobs ?? 0;
  if (waiting && planningQuery.data && failedJobs === 0) setWaiting(false);

  const retryMutation = useMutation({
    mutationFn: () => retryCampaignPlanning(activeWorkspaceId!, campaign.id),
    onSuccess: () => {
      setWaiting(true);
      toast("Retrying preparation. This page updates when it finishes.");
      queryClient.invalidateQueries({ queryKey: planningKey });
      queryClient.invalidateQueries({
        queryKey: ["workspace", activeWorkspaceId, "campaigns", campaign.id],
      });
    },
    onError: (error) => toast(errorMessage(error), "error"),
  });

  if (!activated || failedJobs === 0) return null;

  return (
    <Alert variant="error">
      <span className="flex flex-wrap items-start justify-between gap-3">
        <span className="block min-w-0 space-y-1">
          <span className="block font-semibold">Preparing leads for this campaign failed.</span>
          {planningQuery.data?.failure_reason ? (
            <span className="block break-words text-sm">{planningQuery.data.failure_reason}</span>
          ) : null}
          <span className="block text-sm">
            Nothing is sent to the leads that are not prepared. Retrying continues where
            it stopped.
            {mayExecute ? "" : " Ask a manager to retry."}
          </span>
        </span>
        {mayExecute ? (
          <Button
            type="button"
            size="sm"
            variant="outline"
            loading={retryMutation.isPending}
            disabled={retryMutation.isPending || waiting}
            onClick={() => retryMutation.mutate()}
          >
            <RotateCcw className="h-4 w-4" aria-hidden="true" />
            {waiting ? "Retrying…" : "Retry preparation"}
          </Button>
        ) : null}
      </span>
    </Alert>
  );
}
