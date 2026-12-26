"use client";

import { useState } from "react";

import { formatNumber } from "@/lib/format";
import { cn } from "@/lib/utils";
import type { DailyCount } from "@/types/analytics";

// Three rows sharing the days, each on its own scale: next to hundreds of sent
// emails, two replies would be invisible on a common one.
const SERIES = [
  { key: "sent", label: "Emails sent", bar: "bg-brand-600", height: "h-28" },
  { key: "replies", label: "Real replies", bar: "bg-emerald-600", height: "h-14" },
  { key: "bounces", label: "Bounces", bar: "bg-red-600", height: "h-14" },
] as const;

function dayLabel(date: string, options: Intl.DateTimeFormatOptions) {
  // A calendar day, whatever the browser's timezone.
  return new Intl.DateTimeFormat(undefined, { ...options, timeZone: "UTC" }).format(new Date(date));
}

export function DailyChart({ days }: { days: DailyCount[] }) {
  const [hovered, setHovered] = useState<number | null>(null);
  const day = hovered === null ? null : days[hovered];
  // First, last and a few between: labels never touch.
  const step = Math.max(1, Math.ceil(days.length / 7));

  return (
    <div>
      <div aria-hidden="true" onPointerLeave={() => setHovered(null)}>
        <p className="mb-2 h-5 text-xs text-slate-500">
          {day
            ? dayLabel(day.date, { weekday: "short", day: "numeric", month: "short" })
            : "Point at a day for its numbers"}
        </p>
        {SERIES.map(({ key, label, bar, height }) => {
          const total = days.reduce((sum, d) => sum + d[key], 0);
          const max = Math.max(...days.map((d) => d[key]), 1);
          return (
            <div key={key} className="flex items-end gap-4 border-b border-slate-200 pt-3">
              <div className="w-24 shrink-0 self-center text-xs text-slate-500">
                <span className="block text-base font-bold tabular-nums text-slate-900">
                  {formatNumber(day ? day[key] : total)}
                </span>
                {label}
              </div>
              <div className={cn("flex min-w-0 flex-1 items-end", height)}>
                {days.map((d, i) => (
                  <div
                    key={d.date}
                    onPointerEnter={() => setHovered(i)}
                    className={cn(
                      "flex h-full min-w-0 flex-1 items-end justify-center px-px",
                      hovered === i && "bg-slate-100",
                    )}
                  >
                    <div
                      className={cn("w-full max-w-6 rounded-t", bar)}
                      style={{ height: d[key] ? `max(3px, ${(d[key] / max) * 100}%)` : 0 }}
                    />
                  </div>
                ))}
              </div>
            </div>
          );
        })}
        <div className="flex gap-4 pt-1.5">
          <div className="w-24 shrink-0" />
          <div className="flex min-w-0 flex-1 text-[11px] text-slate-500">
            {days.map((d, i) => (
              <div key={d.date} className={cn(
                  "flex min-w-0 flex-1 justify-center whitespace-nowrap",
                  // Every second label only, on a phone.
                  i % (step * 2) !== 0 && "invisible sm:visible",
                )}
              >
                {i % step === 0 ? dayLabel(d.date, { day: "numeric", month: "short" }) : null}
              </div>
            ))}
          </div>
        </div>
      </div>

      {/* A table ignores the width sr-only gives it, hence the wrapper. */}
      <div className="sr-only">
        <table>
          <caption>Emails sent, real replies and bounces per day</caption>
          <thead>
            <tr>
              <th>Day</th>
              {SERIES.map(({ key, label }) => (
                <th key={key}>{label}</th>
              ))}
            </tr>
          </thead>
          <tbody>
            {days.map((d) => (
              <tr key={d.date}>
                <th>{dayLabel(d.date, { dateStyle: "medium" })}</th>
                {SERIES.map(({ key }) => (
                  <td key={key}>{d[key]}</td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}
