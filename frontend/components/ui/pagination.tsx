import * as React from "react";

import { Button } from "@/components/ui/button";
import { Select } from "@/components/ui/select";
import { cn } from "@/lib/utils";

// Cursor pagination footer. The API only exposes a next cursor, so this offers
// "first page" and "next", not page numbers.
export function CursorPagination({
  summary,
  canGoFirst,
  canGoNext,
  onFirst,
  onNext,
  firstLabel = "First page",
  className,
}: {
  summary?: React.ReactNode;
  canGoFirst: boolean;
  canGoNext: boolean;
  onFirst: () => void;
  onNext: () => void;
  firstLabel?: string;
  className?: string;
}) {
  return (
    <div
      className={cn(
        "flex items-center justify-between gap-3 border-t border-slate-200 px-4 py-3",
        className,
      )}
    >
      <div className="text-xs text-slate-500">{summary}</div>
      <div className="flex items-center gap-2">
        <Button variant="outline" size="sm" disabled={!canGoFirst} onClick={onFirst}>
          {firstLabel}
        </Button>
        <Button variant="outline" size="sm" disabled={!canGoNext} onClick={onNext}>
          Next
        </Button>
      </div>
    </div>
  );
}

// Footer for lists that know their total: page numbers and a page-size choice.
export function NumberedPagination({
  page,
  pageSize,
  pageSizes,
  total,
  onPage,
  onPageSize,
}: {
  page: number;
  pageSize: number;
  pageSizes: readonly number[];
  total: number;
  onPage: (page: number) => void;
  onPageSize: (size: number) => void;
}) {
  const last = Math.max(1, Math.ceil(total / pageSize));
  // First, last, and the pages around the current one; gaps become "…".
  const shown = [...new Set([1, page - 1, page, page + 1, last])]
    .filter((n) => n >= 1 && n <= last)
    .sort((a, b) => a - b);
  const from = (page - 1) * pageSize + 1;
  const to = Math.min(page * pageSize, total);
  return (
    <div className="flex flex-wrap items-center justify-between gap-3 border-t border-slate-200 px-4 py-3">
      <div className="flex items-center gap-3 text-xs text-slate-500">
        <span>
          {from.toLocaleString()}–{to.toLocaleString()} of {total.toLocaleString()}
        </span>
        <label className="flex items-center gap-2">
          Rows per page
          <Select
            value={pageSize}
            onChange={(event) => onPageSize(Number(event.target.value))}
            className="h-8 w-20 text-xs"
          >
            {pageSizes.map((size) => (
              <option key={size} value={size}>
                {size}
              </option>
            ))}
          </Select>
        </label>
      </div>
      <nav aria-label="Pages" className="flex items-center gap-1">
        <Button variant="outline" size="sm" disabled={page <= 1} onClick={() => onPage(page - 1)}>
          Previous
        </Button>
        {shown.map((n, index) => (
          <React.Fragment key={n}>
            {index > 0 && n - shown[index - 1] > 1 ? (
              <span className="px-1 text-xs text-slate-400">…</span>
            ) : null}
            <Button
              variant={n === page ? "primary" : "ghost"}
              size="sm"
              aria-label={`Page ${n}`}
              aria-current={n === page ? "page" : undefined}
              onClick={() => onPage(n)}
            >
              {n}
            </Button>
          </React.Fragment>
        ))}
        <Button variant="outline" size="sm" disabled={page >= last} onClick={() => onPage(page + 1)}>
          Next
        </Button>
      </nav>
    </div>
  );
}
