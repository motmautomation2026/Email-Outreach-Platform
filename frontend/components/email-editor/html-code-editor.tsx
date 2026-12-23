"use client";

import * as React from "react";

import { cn } from "@/lib/utils";

function escapeHtml(text: string) {
  return text.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}

const TOKEN = /(<!--[\s\S]*?(?:-->|$))|(<!?\/?[A-Za-z][^>]*>?)|([^<]+|<)/g;
const ATTR = /(\s+)([^\s=/>"']+)(?:(\s*=\s*)("[^"]*"?|'[^']*'?|[^\s>]+))?/g;

function highlightTag(tag: string) {
  const name = /^<!?\/?[A-Za-z][^\s/>]*/.exec(tag)?.[0] ?? "";
  const rest = tag.slice(name.length);
  const attrs = rest.replace(/>$/, "");
  const close = rest.endsWith(">") ? ">" : "";
  let out = `<span class="text-sky-700">${escapeHtml(name)}</span>`;
  let last = 0;
  for (const match of attrs.matchAll(ATTR)) {
    out += escapeHtml(attrs.slice(last, match.index));
    out += `${match[1]}<span class="text-amber-700">${escapeHtml(match[2])}</span>`;
    if (match[3]) {
      out += `${escapeHtml(match[3])}<span class="text-emerald-700">${escapeHtml(match[4] ?? "")}</span>`;
    }
    last = (match.index ?? 0) + match[0].length;
  }
  out += escapeHtml(attrs.slice(last));
  return out + `<span class="text-sky-700">${escapeHtml(close)}</span>`;
}

// Every character of `source` is escaped before it is wrapped in a span, so the
// result is safe to set as innerHTML.
export function highlightHtml(source: string): string {
  return source.replace(TOKEN, (_m: string, comment?: string, tag?: string, text?: string) => {
    if (comment) return `<span class="text-slate-400">${escapeHtml(comment)}</span>`;
    if (tag) return highlightTag(tag);
    return escapeHtml(text ?? "");
  });
}

// Above this the overlay (re-rendered on every keystroke) made typing lag:
// ~140 ms per key on a 50 KB email. Plain text keeps it fast.
export const HIGHLIGHT_MAX_CHARS = 20_000;

type Props = Omit<React.TextareaHTMLAttributes<HTMLTextAreaElement>, "value" | "onChange"> & {
  value: string;
  onChange: (value: string) => void;
};

// A plain textarea with transparent text over a highlighted copy of the same
// text: native editing, undo, selection and accessibility, plus colours. Above
// HIGHLIGHT_MAX_CHARS the copy is dropped and the textarea shows its own text;
// the textarea stays the same element, so focus and caret survive the switch.
export const HtmlCodeEditor = React.forwardRef<HTMLTextAreaElement, Props>(
  function HtmlCodeEditor({ value, onChange, className, onScroll, ...rest }, ref) {
    const highlightRef = React.useRef<HTMLPreElement>(null);
    const noteId = React.useId();
    const coloured = value.length <= HIGHLIGHT_MAX_CHARS;
    const describedBy =
      [rest["aria-describedby"], coloured ? null : noteId].filter(Boolean).join(" ") || undefined;
    const shared =
      "m-0 whitespace-pre-wrap break-words p-3 font-mono text-xs leading-5 [scrollbar-gutter:stable] [tab-size:2]";
    return (
      <div className="relative">
        {coloured ? (
          <pre
            ref={highlightRef}
            aria-hidden="true"
            className={cn(shared, "pointer-events-none absolute inset-0 overflow-hidden text-slate-900")}
            // The trailing newline keeps a final empty line the same height.
            dangerouslySetInnerHTML={{ __html: `${highlightHtml(value)}\n` }}
          />
        ) : null}
        <textarea
          ref={ref}
          spellCheck={false}
          value={value}
          onChange={(event) => onChange(event.target.value)}
          onScroll={(event) => {
            if (highlightRef.current) {
              highlightRef.current.scrollTop = event.currentTarget.scrollTop;
              highlightRef.current.scrollLeft = event.currentTarget.scrollLeft;
            }
            onScroll?.(event);
          }}
          className={cn(
            shared,
            "relative block min-h-[24rem] w-full resize-y overflow-auto bg-transparent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-brand-600",
            coloured
              ? "text-transparent caret-slate-900 selection:bg-brand-200 selection:text-transparent"
              : "text-slate-900",
            className,
          )}
          {...rest}
          aria-describedby={describedBy}
        />
        {coloured ? null : (
          <p id={noteId} className="border-t border-slate-100 px-3 py-1 text-xs text-slate-500">
            Colours off for large emails to keep typing fast
          </p>
        )}
      </div>
    );
  },
);
