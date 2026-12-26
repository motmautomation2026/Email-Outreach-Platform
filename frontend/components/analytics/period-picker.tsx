"use client";

import { Input } from "@/components/ui/input";
import { SegmentedControl } from "@/components/ui/segmented-control";
import type { PeriodChoice } from "@/lib/analytics-api";
import type { AnalyticsPeriod, PeriodPreset } from "@/types/analytics";

const OPTIONS: { value: PeriodPreset; label: string }[] = [
  { value: "today", label: "Today" },
  { value: "7d", label: "7 days" },
  { value: "30d", label: "30 days" },
  { value: "custom", label: "Custom" },
];
const ALL_TIME = { value: "all" as const, label: "All time" };

/** False while the dates of a custom period are missing or the wrong way round. */
export function isComplete({ preset, start, end }: PeriodChoice): boolean {
  return preset !== "custom" || Boolean(start && end && start <= end);
}

/** `shown` is the period on screen: a custom one starts from its dates. */
export function PeriodPicker({
  value,
  onChange,
  shown,
  allTime = false,
}: {
  value: PeriodChoice;
  onChange: (value: PeriodChoice) => void;
  shown?: AnalyticsPeriod;
  allTime?: boolean;
}) {
  function choose(preset: PeriodPreset) {
    if (preset !== "custom") return onChange({ preset });
    const today = new Date().toLocaleDateString("en-CA"); // YYYY-MM-DD
    onChange({ preset, start: shown?.start_date ?? today, end: shown?.end_date ?? today });
  }

  return (
    <div className="flex flex-wrap items-center gap-2">
      <SegmentedControl
        label="Period"
        options={allTime ? [ALL_TIME, ...OPTIONS] : OPTIONS}
        value={value.preset}
        onChange={choose}
      />
      {value.preset === "custom" ? (
        <div className="flex items-center gap-2 text-sm text-slate-500">
          <Input
            type="date"
            aria-label="From"
            className="h-9 w-auto"
            value={value.start ?? ""}
            max={value.end || undefined}
            onChange={(event) => onChange({ ...value, start: event.target.value })}
          />
          to
          <Input
            type="date"
            aria-label="To"
            className="h-9 w-auto"
            value={value.end ?? ""}
            min={value.start || undefined}
            onChange={(event) => onChange({ ...value, end: event.target.value })}
          />
        </div>
      ) : null}
    </div>
  );
}
