import Link from "next/link";

import { Alert } from "@/components/ui/alert";
import { formatNumber } from "@/lib/format";
import type { CampaignBounceHold, CampaignBounceStats } from "@/types/domain";

/** Amber above 5%, red above 15%. */
export function bounceRateClass(rate: number): string {
  if (rate > 15) return "text-red-700";
  if (rate > 5) return "text-amber-700";
  return "text-slate-900";
}

export function bounceRateHint(stats: CampaignBounceStats): string {
  const total = `${formatNumber(stats.hard_bounced)} of ${formatNumber(stats.sent)} sent emails bounced for good`;
  if (stats.top_reasons.length === 0) return total;
  const reasons = stats.top_reasons.map((r) => `${r.label}: ${formatNumber(r.count)}`);
  return `${total}\nTop reasons:\n${reasons.join("\n")}`;
}

export function heldMailboxesText(hold: CampaignBounceHold): string {
  const names = hold.mailboxes.map((m) => m.email_address);
  if (names.length === 1) return `mailbox ${names[0]} is on hold for bounces`;
  const shown = names.slice(0, 2).join(", ");
  const more = names.length > 2 ? ` and ${names.length - 2} more` : "";
  return `mailboxes ${shown}${more} are on hold for bounces`;
}

export function waitingText(hold: CampaignBounceHold): string {
  return `${formatNumber(hold.waiting)} email${hold.waiting === 1 ? "" : "s"} waiting`;
}

/** The campaign page's notice: which senders are held, with a way to each of them. */
export function CampaignBounceHoldAlert({ hold }: { hold: CampaignBounceHold }) {
  return (
    <Alert variant="error">
      <p className="font-medium">Sending paused: {heldMailboxesText(hold)}.</p>
      <p className="mt-1">
        {waitingText(hold)}. Review and release:{" "}
        {hold.mailboxes.map((mailbox, i) => (
          <span key={mailbox.id}>
            {i > 0 ? ", " : ""}
            <Link href={`/app/mailboxes/${mailbox.id}`} className="font-medium underline">
              {mailbox.email_address}
            </Link>
          </span>
        ))}
      </p>
    </Alert>
  );
}
