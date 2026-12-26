import type { MetricTotals } from "@/types/analytics";

// What the numbers mean, as docs/product/METRICS.md defines them (the server computes
// them in one place; these are only the words and colours).
export const METRIC_HELP = {
  contacted:
    "Leads who were sent at least one campaign email in this period. A lead in two campaigns counts once.",
  unsubscribes: "Unsubscribe rate: leads who unsubscribed ÷ leads contacted.",
  sent: "Campaign emails sent in this period, follow-ups included. Send-test emails are not counted.",
  replies:
    "Leads who wrote back themselves. Reply rate = those leads ÷ leads contacted. Several replies from one lead count once.",
  autoReplies:
    "Leads who sent only out-of-office or other automatic answers. They are never part of the reply rate.",
  bounces:
    "Leads whose email bounced for good (the address or domain does not accept mail) ÷ leads contacted. Temporary bounces are not counted.",
  opens:
    "Leads who opened an email ÷ leads contacted. Approximate: opens are seen through a tiny image, which some email apps block and others load by themselves. Known scanners are left out.",
} as const;

export type MetricTone = "good" | "warn" | "bad" | "neutral";

export const TONE_TEXT: Record<MetricTone, string> = {
  good: "text-emerald-700",
  warn: "text-orange-700",
  bad: "text-red-700",
  neutral: "text-slate-900",
};

/** Under 2% good, up to 5% a warning, above it bad. No colour without leads. */
export function bounceTone(rate: number, contacted: number): MetricTone {
  if (contacted === 0) return "neutral";
  if (rate > 5) return "bad";
  return rate < 2 ? "good" : "warn";
}

/** Under 1% bad, up to 3% a warning, above it good. No colour without leads. */
export function replyTone(rate: number, contacted: number): MetricTone {
  if (contacted === 0) return "neutral";
  if (rate < 1) return "bad";
  return rate > 3 ? "good" : "warn";
}

/** A rate as shown everywhere; a dash when nobody was contacted. */
export function formatRate(rate: number, totals: Pick<MetricTotals, "contacted">): string {
  return totals.contacted === 0 ? "–" : `${rate.toFixed(1)}%`;
}

export type Change = { text: string; direction: "up" | "down" | "same" } | null;

/** Change of a count, in percent. Null when there is nothing to compare with. */
export function countChange(now: number, before: number): Change {
  if (before === 0) return now === 0 ? { text: "0%", direction: "same" } : null;
  return change(Math.round(((now - before) / before) * 100), "%", 0);
}

/** Change of a rate, in percentage points. */
export function rateChange(
  rate: (totals: MetricTotals) => number,
  now: MetricTotals,
  before: MetricTotals,
): Change {
  if (now.contacted === 0 || before.contacted === 0) return null;
  return change(rate(now) - rate(before), " pts", 1);
}

function change(value: number, unit: string, digits: number): Change {
  const shown = Math.abs(value).toFixed(digits);
  if (Number(shown) === 0) return { text: `${shown}${unit}`, direction: "same" };
  return { text: `${shown}${unit}`, direction: value > 0 ? "up" : "down" };
}
