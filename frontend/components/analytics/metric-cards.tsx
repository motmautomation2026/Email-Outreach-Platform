import { MetricHelp } from "@/components/analytics/metric-help";
import { MetricCard } from "@/components/ui/metric-card";
import { Skeleton } from "@/components/ui/skeleton";
import { formatNumber } from "@/lib/format";
import {
  bounceTone,
  countChange,
  formatRate,
  METRIC_HELP,
  rateChange,
  replyTone,
  TONE_TEXT,
  type Change,
} from "@/lib/metrics";
import { cn } from "@/lib/utils";
import type { MetricTotals } from "@/types/analytics";

const GRID = "grid grid-cols-2 gap-3 lg:grid-cols-5";

// `better`: which direction is good news. Volume is neither.
function ChangeLine({
  change,
  better,
  compared,
}: {
  change: Change;
  better?: "up" | "down";
  compared: boolean;
}) {
  if (!compared) return null;
  if (!change) return <span className="text-slate-400">No earlier data to compare</span>;
  const { direction, text } = change;
  const tone =
    direction === "same" || !better
      ? "text-slate-600"
      : direction === better
        ? "text-emerald-700"
        : "text-red-700";
  const said = direction === "same" ? "No change" : direction === "up" ? "Up" : "Down";
  return (
    <span>
      <span className={cn("font-semibold tabular-nums", tone)}>
        <span aria-hidden="true">{direction === "up" ? "▲ " : direction === "down" ? "▼ " : "= "}</span>
        <span className="sr-only">{said} </span>
        {text}
      </span>{" "}
      vs previous
    </span>
  );
}

/** The five headline numbers of the dashboard and of a campaign. */
export function MetricCards({
  totals,
  previous,
  opensTracked,
}: {
  totals: MetricTotals;
  previous: MetricTotals | null;
  opensTracked: boolean;
}) {
  const compared = previous !== null;
  const count = (key: "contacted" | "sent") =>
    previous ? countChange(totals[key], previous[key]) : null;
  const rate = (key: "reply_rate" | "bounce_rate" | "open_rate") =>
    previous ? rateChange((t) => t[key], totals, previous) : null;

  return (
    <div className={GRID}>
      <MetricCard
        label={
          <Label text="Contacted">
            {METRIC_HELP.contacted} {METRIC_HELP.unsubscribes}
          </Label>
        }
        value={formatNumber(totals.contacted)}
        hint={
          <Hint change={<ChangeLine change={count("contacted")} compared={compared} />}>
            {formatRate(totals.unsubscribe_rate, totals)} unsubscribed ({formatNumber(totals.unsubscribes)})
          </Hint>
        }
      />
      <MetricCard
        label={
          <Label text="Real replies" align="end">
            {METRIC_HELP.replies} Auto-replies: {METRIC_HELP.autoReplies}
          </Label>
        }
        value={
          <>
            {formatNumber(totals.replies)}{" "}
            <span
              className={cn("text-base", TONE_TEXT[replyTone(totals.reply_rate, totals.contacted)])}
            >
              {formatRate(totals.reply_rate, totals)}
            </span>
          </>
        }
        hint={
          <Hint change={<ChangeLine change={rate("reply_rate")} better="up" compared={compared} />}>
            +{formatNumber(totals.auto_replies)} auto-repl{totals.auto_replies === 1 ? "y" : "ies"} (
            {formatRate(totals.auto_reply_rate, totals)})
          </Hint>
        }
      />
      <MetricCard
        label={<Label text="Bounce rate">{METRIC_HELP.bounces}</Label>}
        value={
          <span className={TONE_TEXT[bounceTone(totals.bounce_rate, totals.contacted)]}>
            {formatRate(totals.bounce_rate, totals)}
          </span>
        }
        hint={
          <Hint change={<ChangeLine change={rate("bounce_rate")} better="down" compared={compared} />}>
            {formatNumber(totals.bounces)} lead{totals.bounces === 1 ? "" : "s"} bounced
          </Hint>
        }
      />
      <MetricCard
        label={
          <Label text="Open rate" align="end">
            {METRIC_HELP.opens}
          </Label>
        }
        value={
          opensTracked ? (
            <>
              {formatRate(totals.open_rate, totals)}{" "}
              <span className="text-xs font-normal tracking-normal text-slate-500">approximate</span>
            </>
          ) : (
            "–"
          )
        }
        hint={
          opensTracked ? (
            <Hint change={<ChangeLine change={rate("open_rate")} better="up" compared={compared} />}>
              {formatNumber(totals.opens)} lead{totals.opens === 1 ? "" : "s"} opened
            </Hint>
          ) : (
            "Open tracking is off"
          )
        }
      />
      <MetricCard
        className="col-span-2 lg:col-span-1"
        label={
          <Label text="Emails sent" align="end">
            {METRIC_HELP.sent}
          </Label>
        }
        value={formatNumber(totals.sent)}
        hint={
          <Hint change={<ChangeLine change={count("sent")} compared={compared} />}>
            Follow-ups included
          </Hint>
        }
      />
    </div>
  );
}

function Label({
  text,
  align,
  children,
}: {
  text: string;
  align?: "start" | "end";
  children: React.ReactNode;
}) {
  return (
    <span className="flex items-center gap-1">
      {text}
      <MetricHelp metric={text} align={align}>
        {children}
      </MetricHelp>
    </span>
  );
}

function Hint({ change, children }: { change: React.ReactNode; children: React.ReactNode }) {
  return (
    <>
      <span className="block">{children}</span>
      <span className="mt-0.5 block">{change}</span>
    </>
  );
}

/** Same size as the cards, so nothing moves when they arrive. */
export function MetricCardsSkeleton() {
  return (
    <div className={GRID}>
      {Array.from({ length: 5 }, (_, i) => (
        <Skeleton key={i} className="h-[134px] rounded-xl last:col-span-2 lg:last:col-span-1" />
      ))}
    </div>
  );
}
