"use client";

import Link from "next/link";
import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { AlertTriangle } from "lucide-react";

import { MetricCards, MetricCardsSkeleton } from "@/components/analytics/metric-cards";
import { metricColumns, MetricTable, type Column } from "@/components/analytics/metric-table";
import { isComplete, PeriodPicker } from "@/components/analytics/period-picker";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Card, CardHeader } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { CampaignStatusBadge, StatusBadge, type Tone } from "@/components/ui/status-badge";
import { getDashboard, type PeriodChoice } from "@/lib/analytics-api";
import { errorMessage } from "@/lib/errors";
import { formatDate, formatDateTime, formatNumber, formatRelativeTime } from "@/lib/format";
import { cn } from "@/lib/utils";
import { useWorkspace } from "@/lib/workspace-context";
import type {
  AttentionItem,
  Dashboard,
  DashboardCampaign,
  DashboardMailbox,
  LatestReply,
} from "@/types/analytics";

import { AttentionList, attentionText } from "./attention-list";
import { DailyChart } from "./daily-chart";

const MAILBOX_STATUS: Record<DashboardMailbox["status"], { label: string; tone: Tone }> = {
  CONNECTED: { label: "Connected", tone: "success" },
  ON_HOLD: { label: "On hold", tone: "danger" },
  RECONNECT: { label: "Reconnect", tone: "warning" },
  DISCONNECTED: { label: "Disconnected", tone: "muted" },
};

function When({ at, never }: { at: string | null; never: string }) {
  return at ? <span title={formatDateTime(at)}>{formatRelativeTime(at)}</span> : never;
}

const NAME_LINK =
  "font-semibold text-slate-900 hover:text-brand-700 focus-visible:outline-none focus-visible:underline";

function campaignColumns(attention: AttentionItem[], opensTracked: boolean) {
  const m = metricColumns<DashboardCampaign>(opensTracked);
  const columns: Column<DashboardCampaign>[] = [
    {
      key: "name",
      label: "Campaign",
      sortBy: (c) => c.name,
      cell: (c) => {
        const flags = attention.filter((item) => item.campaign_id === c.id).map(attentionText);
        return (
          <span className="flex min-w-40 max-w-64 items-center gap-1.5">
            <Link href={`/app/campaigns/${c.id}/analytics`} title={c.name} className={cn("truncate", NAME_LINK)}>
              {c.name}
            </Link>
            {flags.length > 0 ? (
              <span title={flags.join("\n")} className="shrink-0">
                <AlertTriangle className="h-3.5 w-3.5 text-orange-600" aria-hidden="true" />
                <span className="sr-only">Needs attention: {flags.join(", ")}</span>
              </span>
            ) : null}
          </span>
        );
      },
    },
    {
      key: "status",
      label: "Status",
      sortBy: (c) => c.status,
      cell: (c) => <CampaignStatusBadge status={c.status} />,
    },
    m.contacted,
    m.sent,
    m.replies,
    m.replyRate,
    m.autoReplies,
    m.bounceRate,
    m.openRate,
    {
      key: "last_activity",
      label: "Last activity",
      help: "The latest email sent or reply received, in any period",
      numeric: true,
      sortBy: (c) => (c.last_activity_at ? Date.parse(c.last_activity_at) : null),
      cell: (c) => <When at={c.last_activity_at} never="None yet" />,
    },
  ];
  return columns;
}

function mailboxColumns(syncKnown: boolean, opensTracked: boolean): Column<DashboardMailbox>[] {
  const m = metricColumns<DashboardMailbox>(opensTracked);
  return [
    {
      key: "mailbox",
      label: "Mailbox",
      cell: (mb) => (
        <Link href={`/app/mailboxes/${mb.id}`} className={NAME_LINK}>
          {mb.email_address}
        </Link>
      ),
    },
    {
      key: "status",
      label: "Status",
      cell: (mb) => (
        <StatusBadge tone={MAILBOX_STATUS[mb.status].tone}>{MAILBOX_STATUS[mb.status].label}</StatusBadge>
      ),
    },
    {
      key: "sent_today",
      label: "Sent today / limit",
      help: "Campaign emails sent since midnight. The limit itself is counted over the last 24 hours.",
      numeric: true,
      cell: (mb) =>
        `${formatNumber(mb.sent_today)} / ${mb.daily_limit === null ? "no limit" : formatNumber(mb.daily_limit)}`,
    },
    m.bounceRate,
    m.replies,
    {
      key: "last_sync",
      label: "Last sync",
      help: "When the mailbox was last fully checked for replies",
      numeric: true,
      cell: (mb) => (syncKnown ? <When at={mb.last_sync_at} never="Never" /> : "Unknown"),
    },
  ];
}

function LatestReplies({ replies }: { replies: LatestReply[] }) {
  return (
    <Card>
      <CardHeader title="Latest real replies" />
      {replies.length === 0 ? (
        <p className="py-8 text-center text-sm text-slate-500">No replies yet.</p>
      ) : (
        <ul className="mt-2 divide-y divide-slate-100">
          {replies.map((reply) => (
            <li key={reply.conversation_id}>
              <Link
                href={`/app/inbox?tab=REPLIES&cid=${reply.conversation_id}`}
                className="-mx-2 block rounded-lg px-2 py-2.5 hover:bg-slate-50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand-500"
              >
                <span className="flex items-baseline justify-between gap-3">
                  <span className="truncate text-sm font-semibold text-slate-900">
                    {reply.sender_name || reply.sender_email}
                  </span>
                  <span className="shrink-0 text-xs text-slate-500">
                    <When at={reply.received_at} never="" />
                  </span>
                </span>
                <span className="block truncate text-[13px] text-slate-600">{reply.snippet}</span>
                <span className="block truncate text-xs text-slate-500">{reply.campaign_name}</span>
              </Link>
            </li>
          ))}
        </ul>
      )}
    </Card>
  );
}

function DashboardSkeleton() {
  return (
    <div aria-busy="true" aria-label="Loading the dashboard" className="space-y-6">
      <MetricCardsSkeleton />
      <Skeleton className="h-[100px] rounded-xl" />
      <Skeleton className="h-[400px] rounded-xl" />
      <Skeleton className="h-[260px] rounded-xl" />
    </div>
  );
}

function periodText({ start_date, end_date, timezone }: Dashboard["period"]): string {
  if (!start_date || !end_date) return "";
  const from = formatDate(`${start_date}T00:00`);
  const days = start_date === end_date ? from : `${from} – ${formatDate(`${end_date}T00:00`)}`;
  return `${days} (${timezone})`;
}

export function DashboardOverview() {
  const { activeWorkspaceId } = useWorkspace();
  const [period, setPeriod] = useState<PeriodChoice>({ preset: "7d" });

  const query = useQuery({
    queryKey: ["workspace", activeWorkspaceId, "analytics", "dashboard", period],
    queryFn: () => getDashboard(activeWorkspaceId as string, period),
    enabled: Boolean(activeWorkspaceId) && isComplete(period),
    // The numbers stay in place while another period loads, but never another workspace's.
    placeholderData: (previous, previousQuery) =>
      previousQuery?.queryKey[1] === activeWorkspaceId ? previous : undefined,
  });
  const data = query.data;

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-2">
        <PeriodPicker value={period} onChange={setPeriod} shown={data?.period} />
        <p className="min-h-5 text-sm text-slate-500">{data ? periodText(data.period) : null}</p>
      </div>

      {query.isError ? (
        <Alert variant="error">
          <p className="font-medium">The dashboard could not be loaded.</p>
          <p className="mt-1">{errorMessage(query.error)}</p>
          <Button variant="outline" size="sm" className="mt-3" onClick={() => query.refetch()}>
            Try again
          </Button>
        </Alert>
      ) : !data ? (
        <DashboardSkeleton />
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
          <AttentionList items={data.attention} />
          <Card>
            <CardHeader title="Day by day" />
            <div className="mt-3">
              <DailyChart days={data.daily} />
            </div>
          </Card>
          <Card padded={false} className="overflow-hidden">
            <CardHeader title="Campaigns" className="px-4 py-4 sm:px-5" />
            <MetricTable
              label="Campaigns"
              columns={campaignColumns(data.attention, data.open_tracking_supported)}
              rows={data.campaigns}
              rowKey={(c) => c.id}
              initialSort={{ key: "last_activity", direction: "desc" }}
              empty="No campaign has been started yet."
            />
          </Card>
          <div className="grid items-start gap-6 xl:grid-cols-[minmax(0,2fr)_minmax(0,1fr)]">
            <Card padded={false} className="overflow-hidden">
              <CardHeader title="Mailboxes" className="px-4 py-4 sm:px-5" />
              <MetricTable
                label="Mailboxes"
                columns={mailboxColumns(data.sync_times_available, data.open_tracking_supported)}
                rows={data.mailboxes}
                rowKey={(mb) => mb.id}
                empty="No mailbox is connected yet."
              />
            </Card>
            <LatestReplies replies={data.latest_replies} />
          </div>
        </div>
      )}
    </div>
  );
}
