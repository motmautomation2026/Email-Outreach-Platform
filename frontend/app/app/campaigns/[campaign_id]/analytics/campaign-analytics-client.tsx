"use client";

import Link from "next/link";
import { useParams } from "next/navigation";
import { useState } from "react";
import { useQuery } from "@tanstack/react-query";

import { MetricCards, MetricCardsSkeleton } from "@/components/analytics/metric-cards";
import { metricColumns, MetricTable } from "@/components/analytics/metric-table";
import { isComplete, PeriodPicker } from "@/components/analytics/period-picker";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Card, CardHeader } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { getCampaignAnalytics, type PeriodChoice } from "@/lib/analytics-api";
import { errorMessage } from "@/lib/errors";
import { cn } from "@/lib/utils";
import { useWorkspace } from "@/lib/workspace-context";
import type { CampaignAnalytics } from "@/types/analytics";

function Breakdown({ data }: { data: CampaignAnalytics }) {
  const step = metricColumns<CampaignAnalytics["steps"][number]>(data.open_tracking_supported);
  const mailbox = metricColumns<CampaignAnalytics["mailboxes"][number]>(data.open_tracking_supported);
  return (
    <>
      <Card padded={false} className="overflow-hidden">
        <CardHeader
          title="By step"
          description="A lead who answered two steps counts in both."
          className="px-4 py-4 sm:px-5"
        />
        <MetricTable
          label="Steps"
          columns={[
            {
              key: "step",
              label: "Step",
              cell: (s) => (
                <span className="block max-w-md">
                  <span className="font-semibold text-slate-900">Email {data.steps.indexOf(s) + 1}</span>
                  {s.subject ? (
                    <span className="block truncate text-slate-500" title={s.subject}>
                      {s.subject}
                    </span>
                  ) : null}
                </span>
              ),
            },
            step.sent,
            step.replies,
            step.replyRate,
            step.autoReplies,
            step.bounces,
            step.bounceRate,
          ]}
          rows={data.steps}
          rowKey={(s) => s.step_id}
          empty="This campaign has no email steps yet."
        />
      </Card>
      <Card padded={false} className="overflow-hidden">
        <CardHeader title="By mailbox" className="px-4 py-4 sm:px-5" />
        <MetricTable
          label="Mailboxes"
          columns={[
            {
              key: "mailbox",
              label: "Mailbox",
              cell: (mb) => (
                <Link
                  href={`/app/mailboxes/${mb.mailbox_id}`}
                  className="font-semibold text-slate-900 hover:text-brand-700"
                >
                  {mb.email_address}
                </Link>
              ),
            },
            mailbox.contacted,
            mailbox.sent,
            mailbox.replies,
            mailbox.replyRate,
            mailbox.autoReplies,
            mailbox.bounces,
            mailbox.bounceRate,
          ]}
          rows={data.mailboxes}
          rowKey={(mb) => mb.mailbox_id}
          empty="No mailbox sends for this campaign yet."
        />
      </Card>
    </>
  );
}

export function CampaignAnalyticsClient() {
  const { campaign_id: campaignId } = useParams<{ campaign_id: string }>();
  const { activeWorkspaceId } = useWorkspace();
  const [period, setPeriod] = useState<PeriodChoice>({ preset: "all" });

  const query = useQuery({
    queryKey: ["workspace", activeWorkspaceId, "analytics", "campaign", campaignId, period],
    queryFn: () => getCampaignAnalytics(activeWorkspaceId as string, campaignId, period),
    enabled: Boolean(activeWorkspaceId && campaignId) && isComplete(period),
    placeholderData: (previous, previousQuery) =>
      previousQuery?.queryKey[4] === campaignId ? previous : undefined,
  });
  const data = query.data;

  return (
    <div className="space-y-6">
      <PeriodPicker value={period} onChange={setPeriod} shown={data?.period} allTime />
      {query.isError ? (
        <Alert variant="error">
          <p className="font-medium">The campaign&apos;s numbers could not be loaded.</p>
          <p className="mt-1">{errorMessage(query.error)}</p>
          <Button variant="outline" size="sm" className="mt-3" onClick={() => query.refetch()}>
            Try again
          </Button>
        </Alert>
      ) : !data ? (
        <div aria-busy="true" aria-label="Loading the campaign's numbers" className="space-y-6">
          <MetricCardsSkeleton />
          <Skeleton className="h-[220px] rounded-xl" />
          <Skeleton className="h-[160px] rounded-xl" />
        </div>
      ) : (
        <div
          aria-busy={query.isPlaceholderData}
          className={cn("space-y-6 transition-opacity", query.isPlaceholderData && "opacity-60")}
        >
          <MetricCards
            totals={data.totals}
            previous={data.previous}
            opensTracked={data.open_tracking_supported}
          />
          <Breakdown data={data} />
        </div>
      )}
    </div>
  );
}
