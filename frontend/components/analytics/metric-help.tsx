import { CircleHelp } from "lucide-react";

import { Popover } from "@/components/ui/popover";

/** The small "?" next to a metric: its definition, by mouse, touch or keyboard. */
export function MetricHelp({
  metric,
  children,
  align,
}: {
  metric: string;
  children: React.ReactNode;
  align?: "start" | "end";
}) {
  return (
    <Popover
      label={`What "${metric}" means`}
      align={align}
      className="w-64 p-3 text-xs font-normal leading-5 text-slate-600"
      trigger={({ toggle, ariaProps }) => (
        <button
          type="button"
          onClick={toggle}
          aria-label={`What does "${metric}" mean?`}
          className="flex rounded-full p-0.5 text-slate-400 hover:text-slate-600 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand-500"
          {...ariaProps}
        >
          <CircleHelp className="h-3.5 w-3.5" aria-hidden="true" />
        </button>
      )}
    >
      {children}
    </Popover>
  );
}
