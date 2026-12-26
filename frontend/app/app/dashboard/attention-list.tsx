"use client";

import Link from "next/link";
import { useState } from "react";
import { AlertTriangle, CheckCircle2, ChevronRight, MessageSquare } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Card, CardHeader } from "@/components/ui/card";
import { formatNumber, formatRelativeTime } from "@/lib/format";
import type { AttentionItem } from "@/types/analytics";

const SHOWN = 6;

/** What is wrong, in a few words; the item's name goes in front of it. */
export function attentionText(item: AttentionItem): string {
  const count = item.count ?? 0;
  const s = count === 1 ? "" : "s";
  switch (item.kind) {
    case "WORKSPACE_ON_HOLD":
      return "Sending is on hold for the whole workspace";
    case "MAILBOX_ON_HOLD":
      return "on safety hold, not sending";
    case "MAILBOX_RECONNECT":
      return "needs reconnecting";
    case "MAILBOX_NOT_SYNCED":
      return item.last_sync_at
        ? `replies last checked ${formatRelativeTime(item.last_sync_at)}`
        : "replies never checked yet";
    case "CAMPAIGN_ERROR":
      return "stopped with an error";
    case "CAMPAIGN_STUCK_PREPARING":
      return "stuck while preparing emails";
    case "CAMPAIGN_HIGH_BOUNCE":
      return `bounce rate ${(item.bounce_rate ?? 0).toFixed(1)}% in this period`;
    case "UNKNOWN_OUTCOME":
      return `${formatNumber(count)} email${s} with an unconfirmed result (sent or not?)`;
    case "UNREAD_REPLIES":
      return `${formatNumber(count)} unread repl${count === 1 ? "y" : "ies"}`;
  }
}

function href(item: AttentionItem): string {
  if (item.kind === "UNREAD_REPLIES") return "/app/inbox?tab=REPLIES&filter=UNREAD";
  if (item.mailbox_id) return `/app/mailboxes/${item.mailbox_id}`;
  if (!item.campaign_id) return "/app/mailboxes";
  const page = item.kind === "CAMPAIGN_HIGH_BOUNCE" ? "analytics" : "overview";
  return `/app/campaigns/${item.campaign_id}/${page}`;
}

export function AttentionList({ items }: { items: AttentionItem[] }) {
  const [all, setAll] = useState(false);

  return (
    <Card>
      <CardHeader title={items.length ? `Needs attention (${items.length})` : "Needs attention"} />
      {items.length === 0 ? (
        <p className="mt-3 flex items-center gap-2 text-sm text-slate-600">
          <CheckCircle2 className="h-4 w-4 text-emerald-600" aria-hidden="true" />
          Nothing needs your attention right now.
        </p>
      ) : (
        <ul className="mt-2 grid gap-x-6 lg:grid-cols-2">
          {(all ? items : items.slice(0, SHOWN)).map((item) => (
            <li key={`${item.kind}-${item.mailbox_id ?? item.campaign_id}`} className="min-w-0">
              <Link
                href={href(item)}
                className="group -mx-2 flex items-center gap-2.5 rounded-lg px-2 py-2 text-sm text-slate-600 hover:bg-slate-50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand-500"
              >
                {item.kind === "UNREAD_REPLIES" ? (
                  <MessageSquare className="h-4 w-4 shrink-0 text-brand-600" aria-hidden="true" />
                ) : (
                  <AlertTriangle className="h-4 w-4 shrink-0 text-orange-600" aria-hidden="true" />
                )}
                <span className="min-w-0 flex-1 break-words">
                  {item.name ? (
                    <>
                      <span className="font-semibold text-slate-900">{item.name}</span>:{" "}
                    </>
                  ) : null}
                  {attentionText(item)}
                </span>
                <ChevronRight className="h-4 w-4 shrink-0 text-slate-300 group-hover:text-slate-500" aria-hidden="true" />
              </Link>
            </li>
          ))}
        </ul>
      )}
      {items.length > SHOWN ? (
        <Button variant="ghost" size="sm" className="mt-1" onClick={() => setAll(!all)}>
          {all ? "Show fewer" : `Show all ${items.length}`}
        </Button>
      ) : null}
    </Card>
  );
}
