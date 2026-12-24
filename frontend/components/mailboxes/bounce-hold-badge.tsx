import { ShieldAlert } from "lucide-react";

import { StatusBadge } from "@/components/ui/status-badge";
import { formatDate, formatNumber } from "@/lib/format";
import type { MailboxBounceHold } from "@/types/domain";

/** "30.0% bounced (12 of 40)", or null when the hold carries no numbers. */
export function bounceNumbers(hold: {
  bounce_rate?: number | null;
  bounced?: number | null;
  sent?: number | null;
}): string | null {
  if (hold.bounce_rate == null || hold.bounced == null || hold.sent == null) return null;
  return `${hold.bounce_rate.toFixed(1)}% bounced (${formatNumber(hold.bounced)} of ${formatNumber(hold.sent)})`;
}

/** Shown in place of "Connected" / "Healthy" while bounces keep a mailbox paused. */
export function BounceHoldBadge({ hold }: { hold: MailboxBounceHold }) {
  return (
    <span className="inline-flex flex-wrap items-center gap-x-2 gap-y-1">
      <StatusBadge tone="danger" icon={<ShieldAlert aria-hidden="true" />}>
        Paused: {bounceNumbers(hold) ?? "too many emails bounced"}
      </StatusBadge>
      <span className="text-xs text-red-700">since {formatDate(hold.held_at)}</span>
    </span>
  );
}
