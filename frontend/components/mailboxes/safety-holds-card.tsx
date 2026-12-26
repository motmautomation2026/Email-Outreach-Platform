"use client";

import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ShieldAlert } from "lucide-react";

import { bounceNumbers } from "@/components/mailboxes/bounce-hold-badge";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { ApiError } from "@/lib/api-client";
import { formatDateTime, formatNumber } from "@/lib/format";
import { listSafetyHolds, releaseSafetyHold } from "@/lib/safety-holds-api";
import type { SafetyHold } from "@/types/domain";

const KIND_TITLE: Record<SafetyHold["kind"], string> = {
  HIGH_BOUNCE_RATE: "Paused: too many emails bounced",
  RESYNC: "Paused: inbox sync needs to catch up",
  OTHER: "Paused for safety",
};

const KIND_ADVICE: Record<SafetyHold["kind"], string> = {
  HIGH_BOUNCE_RATE:
    "A high bounce rate damages a mailbox's reputation with Gmail and Outlook. Before you release it, check the list that bounced: remove bad addresses or verify the list, otherwise the mailbox will be paused again.",
  RESYNC:
    "This clears by itself once the inbox has been fully re-read. Release it only if you are sure no replies were missed.",
  OTHER: "Release it once you have looked into the reason shown.",
};

// A release stands until the UTC day ends (safety/evaluator.py, end_of_utc_day);
// shown in the reader's own time zone.
function releaseLastsUntil(): Date {
  const now = new Date();
  return new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), now.getUTCDate() + 1));
}

function ReleaseDetails({ hold }: { hold: SafetyHold }) {
  if (hold.kind !== "HIGH_BOUNCE_RATE") return <p>{KIND_ADVICE[hold.kind]}</p>;
  const numbers = bounceNumbers(hold);
  const reasons = hold.top_reasons ?? [];
  return (
    <div className="space-y-3">
      <p className="font-semibold text-slate-900">{numbers ? `${numbers}.` : hold.reason}</p>
      {reasons.length > 0 ? (
        <div>
          <p>Top bounce reasons:</p>
          <ul className="list-disc pl-5">
            {reasons.map((reason) => (
              <li key={reason.label}>
                {reason.label}: {formatNumber(reason.count)}
              </li>
            ))}
          </ul>
        </div>
      ) : null}
      <Alert variant="warning">
        Releasing keeps sending to the same list; high bounces can damage this domain&apos;s
        reputation.
      </Alert>
      <p>
        Waiting emails go out again within this mailbox&apos;s daily limit and spacing. It
        won&apos;t be paused for bounces again before {formatDateTime(releaseLastsUntil())}; if
        its bounce rate is still over the limit then, it will be.
      </p>
    </div>
  );
}

/** Why this mailbox is not sending, and a way for a person to let it send again.
 * Shows nothing when the mailbox has no active hold. */
/** Also used by the mailbox page, to fetch the holds together with the mailbox. */
export const safetyHoldsQuery = (workspaceId: string, mailboxId: string) => ({
  queryKey: ["workspace", workspaceId, "mailbox", mailboxId, "safety-holds"],
  queryFn: () => listSafetyHolds(workspaceId, mailboxId),
});

export function SafetyHoldsCard({
  workspaceId,
  mailboxId,
  canManage,
}: {
  workspaceId: string;
  mailboxId: string;
  canManage: boolean;
}) {
  const queryClient = useQueryClient();
  const [error, setError] = useState<string | null>(null);
  const [confirming, setConfirming] = useState<SafetyHold | null>(null);

  const query = useQuery(safetyHoldsQuery(workspaceId, mailboxId));

  const release = useMutation({
    mutationFn: (holdId: string) => releaseSafetyHold(workspaceId, mailboxId, holdId),
    onSuccess: () => {
      setError(null);
      // The mailbox (its holds included), the mailbox list and the campaigns all
      // show the hold.
      for (const key of [["mailbox", mailboxId], ["mailboxes"], ["campaigns"]]) {
        queryClient.invalidateQueries({ queryKey: ["workspace", workspaceId, ...key] });
      }
    },
    onSettled: () => setConfirming(null),
    onError: (err) => {
      setError(
        err instanceof ApiError && err.status === 403
          ? "You don't have permission to release a hold."
          : "We couldn't release the hold. Please try again.",
      );
    },
  });

  const holds = query.data ?? [];
  if (query.isLoading || query.error || holds.length === 0) return null;

  return (
    <section
      className="space-y-4 rounded-xl border border-red-200 bg-red-50/60 p-6"
      data-testid="safety-holds"
    >
      <h2 className="flex items-center gap-2 text-base font-bold text-red-900">
        <ShieldAlert className="h-4 w-4" aria-hidden="true" />
        This mailbox is not sending
      </h2>
      {error ? <Alert variant="error">{error}</Alert> : null}
      <ul className="space-y-4">
        {holds.map((hold) => (
          <li key={hold.id} className="space-y-1 text-sm text-red-900">
            <p className="font-semibold">{KIND_TITLE[hold.kind]}</p>
            <p>{hold.reason}</p>
            <p className="text-red-800">{KIND_ADVICE[hold.kind]}</p>
            {canManage ? (
              <Button
                variant="outline"
                className="mt-2 bg-white"
                disabled={release.isPending}
                onClick={() => setConfirming(hold)}
              >
                Release hold
              </Button>
            ) : (
              <p className="text-xs text-red-800">
                A manager or admin can release this.
              </p>
            )}
          </li>
        ))}
      </ul>
      <ConfirmDialog
        open={confirming !== null}
        title="Release this hold?"
        description={confirming ? <ReleaseDetails hold={confirming} /> : null}
        confirmLabel="Release hold"
        tone="danger"
        loading={release.isPending}
        onConfirm={() => confirming && release.mutate(confirming.id)}
        onCancel={() => setConfirming(null)}
      />
    </section>
  );
}
