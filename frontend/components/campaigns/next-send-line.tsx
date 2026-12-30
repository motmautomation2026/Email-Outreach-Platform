import Link from "next/link";

import { formatDate, formatDateTime, formatNumber } from "@/lib/format";
import type { CampaignNextSend } from "@/types/domain";

const BECAUSE: Partial<Record<CampaignNextSend["reason"], string>> = {
  CAMPAIGN_START: "that is when the campaign is set to start",
  PLANNED: "emails are spread out over the day and follow-ups wait their delay",
  OUTSIDE_WINDOW: "it is outside the campaign's sending hours now",
  DAILY_LIMIT: "the sender mailboxes have reached their daily limit",
  MAILBOX_COOLDOWN: "the email provider asked the sender mailbox to slow down",
};

/** Under the campaign title: when it sends next, or why it does not (SCRUM-169). */
export function NextSendLine({
  nextSend,
  campaignId,
}: {
  nextSend: CampaignNextSend;
  campaignId: string;
}) {
  const because = BECAUSE[nextSend.reason];
  return (
    <p className="mt-1 text-sm text-slate-600">
      {nextSend.at && because ? (
        <>
          Next send at <span className="font-semibold">{formatDateTime(nextSend.at)}</span> because{" "}
          {because}.
        </>
      ) : nextSend.reason === "MAILBOX_UNAVAILABLE" ? (
        <>
          Nothing is being sent because no sender mailbox can send right now: each one is
          disconnected, on hold or has no daily limit set.{" "}
          <Link
            href={`/app/campaigns/${campaignId}/senders`}
            className="font-medium text-brand-700 hover:underline"
          >
            Check the senders
          </Link>
        </>
      ) : nextSend.reason === "PREPARING" ? (
        "Nothing is being sent yet because the emails are still being prepared."
      ) : nextSend.reason === "NOTHING_WAITING" ? (
        "No emails are waiting to be sent."
      ) : (
        "The next email is due now."
      )}
      {nextSend.per_day ? <> Up to {formatNumber(nextSend.per_day)} per day</> : null}
      {nextSend.per_day && nextSend.finishes_at ? (
        <>
          , finishes around{" "}
          <span className="font-semibold">{formatDate(nextSend.finishes_at)}</span>
        </>
      ) : null}
      {nextSend.per_day ? "." : null}
    </p>
  );
}
