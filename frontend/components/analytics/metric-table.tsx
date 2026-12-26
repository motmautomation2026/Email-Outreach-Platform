"use client";

import { useState } from "react";

import { formatNumber } from "@/lib/format";
import { bounceTone, formatRate, METRIC_HELP, replyTone, TONE_TEXT } from "@/lib/metrics";
import { cn } from "@/lib/utils";
import type { MetricTotals } from "@/types/analytics";

export type Column<Row> = {
  key: string;
  label: string;
  help?: string;
  /** Numbers are right-aligned. */
  numeric?: boolean;
  /** What to sort by; null goes last. Columns without it are not sortable. */
  sortBy?: (row: Row) => string | number | null;
  cell: (row: Row) => React.ReactNode;
};

/** The columns every breakdown shares, so a number never changes name or colour. */
export function metricColumns<Row extends { totals: MetricTotals }>(
  opensTracked: boolean,
): Record<
  "contacted" | "sent" | "replies" | "replyRate" | "autoReplies" | "bounces" | "bounceRate" | "openRate",
  Column<Row>
> {
  const count = (
    key: "contacted" | "sent" | "replies" | "auto_replies" | "bounces",
    label: string,
    help: string,
  ): Column<Row> => ({
    key,
    label,
    help,
    numeric: true,
    sortBy: (row) => row.totals[key],
    cell: (row) => formatNumber(row.totals[key]),
  });
  const rate = (
    key: "reply_rate" | "bounce_rate" | "open_rate",
    label: string,
    help: string,
    tone: (rate: number, contacted: number) => keyof typeof TONE_TEXT,
  ): Column<Row> => ({
    key,
    label,
    help,
    numeric: true,
    sortBy: ({ totals }) => (totals.contacted === 0 ? null : totals[key]),
    cell: ({ totals }) => (
      <span className={cn("font-semibold", TONE_TEXT[tone(totals[key], totals.contacted)])}>
        {formatRate(totals[key], totals)}
      </span>
    ),
  });
  return {
    contacted: count("contacted", "Contacted", METRIC_HELP.contacted),
    sent: count("sent", "Sent", METRIC_HELP.sent),
    replies: count("replies", "Replies", METRIC_HELP.replies),
    replyRate: rate("reply_rate", "Reply %", METRIC_HELP.replies, replyTone),
    autoReplies: count("auto_replies", "Auto-replies", METRIC_HELP.autoReplies),
    bounces: count("bounces", "Bounces", METRIC_HELP.bounces),
    bounceRate: rate("bounce_rate", "Bounce %", METRIC_HELP.bounces, bounceTone),
    openRate: opensTracked
      ? rate("open_rate", "Open %", METRIC_HELP.opens, () => "neutral")
      : { key: "open_rate", label: "Open %", help: "Open tracking is off", numeric: true, cell: () => "–" },
  };
}

type Sort = { key: string; direction: "asc" | "desc" };

export function MetricTable<Row>({
  label,
  columns,
  rows,
  rowKey,
  initialSort,
  empty,
}: {
  label: string;
  columns: Column<Row>[];
  rows: Row[];
  rowKey: (row: Row) => string;
  /** Without it the rows keep their order and the headers do not sort. */
  initialSort?: Sort;
  empty: string;
}) {
  const [sort, setSort] = useState(initialSort);
  const sortBy = columns.find((column) => column.key === sort?.key)?.sortBy;
  const sorted =
    sort && sortBy
      ? [...rows].sort((a, b) => {
          const [x, y] = [sortBy(a), sortBy(b)];
          if (x === null || y === null) return x === y ? 0 : x === null ? 1 : -1;
          const order =
            typeof x === "string" && typeof y === "string" ? x.localeCompare(y) : Number(x) - Number(y);
          return sort.direction === "asc" ? order : -order;
        })
      : rows;

  if (rows.length === 0) {
    return <p className="px-4 py-8 text-center text-sm text-slate-500">{empty}</p>;
  }
  return (
    <div className="overflow-x-auto">
      <table aria-label={label} className="w-full text-left text-[13px]">
        <thead>
          <tr className="border-y border-slate-200 bg-slate-50/70 text-xs text-slate-500">
            {columns.map((column) => {
              const active = sort?.key === column.key ? sort.direction : null;
              const align = column.numeric ? "text-right" : "";
              if (!sort || !column.sortBy) {
                return (
                  <th key={column.key} title={column.help} className={cn("whitespace-nowrap px-3 py-2.5 first:pl-4 last:pr-4 sm:first:pl-5 sm:last:pr-5 font-semibold", align)}>
                    {column.label}
                  </th>
                );
              }
              return (
                <th
                  key={column.key}
                  className={cn("whitespace-nowrap px-3 py-2.5 first:pl-4 last:pr-4 sm:first:pl-5 sm:last:pr-5 font-semibold", align)}
                  aria-sort={active === "asc" ? "ascending" : active === "desc" ? "descending" : "none"}
                >
                  <button
                    type="button"
                    title={column.help}
                    onClick={() =>
                      setSort({
                        key: column.key,
                        // Numbers and dates are most useful from the top.
                        direction: active ? (active === "asc" ? "desc" : "asc") : column.numeric ? "desc" : "asc",
                      })
                    }
                    className={cn(
                      "inline-flex items-center gap-1 rounded align-top hover:text-slate-900 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand-500",
                      column.numeric && "flex-row-reverse", // keeps the label above its numbers
                    )}
                  >
                    {column.label}
                    <span aria-hidden="true" className="w-2 text-[9px]">
                      {active === "asc" ? "▲" : active === "desc" ? "▼" : ""}
                    </span>
                  </button>
                </th>
              );
            })}
          </tr>
        </thead>
        <tbody className="divide-y divide-slate-100">
          {sorted.map((row) => (
            <tr key={rowKey(row)} className="hover:bg-slate-50/60">
              {columns.map((column) => (
                <td
                  key={column.key}
                  className={cn("px-3 py-2.5 first:pl-4 last:pr-4 sm:first:pl-5 sm:last:pr-5 text-slate-700", column.numeric && "whitespace-nowrap text-right tabular-nums")}
                >
                  {column.cell(row)}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
