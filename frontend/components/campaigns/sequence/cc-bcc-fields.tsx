"use client";

import * as React from "react";
import { X } from "lucide-react";

import { VariablePicker } from "@/components/email-editor/variable-picker";

// ADR-0027 D2. The server is the authority (it also refuses unknown variables and
// the sending mailbox); these checks only give instant feedback while typing.
export const MAX_COPIES = 5;
const ADDRESS_RE = /^[^\s@<>",;]+@[^\s@<>",;]+\.[^\s@<>",;]+$/;
const VARIABLE_RE = /^\{\{\s*[a-zA-Z0-9_.]+\s*\}\}$/;

export type Copies = { cc: string[]; bcc: string[] };

export function copyEntryProblem(
  entry: string,
  field: Copies,
  target: "cc" | "bcc",
  allowVariables: boolean,
): string | null {
  const other = target === "cc" ? field.bcc : field.cc;
  const same = (a: string) => a.toLowerCase() === entry.toLowerCase();
  if (entry.includes("{") || entry.includes("}")) {
    if (!allowVariables) return "Use an email address here, not a variable.";
    if (!VARIABLE_RE.test(entry)) {
      return "Use one address or exactly one variable, like {{custom.assistant_email}}.";
    }
  } else if (!ADDRESS_RE.test(entry)) {
    return `“${entry}” isn't a valid email address.`;
  }
  if (field[target].some(same)) return "Already added.";
  if (other.some(same)) return `Already in ${target === "cc" ? "BCC" : "CC"}.`;
  if (field[target].length >= MAX_COPIES) return `At most ${MAX_COPIES} addresses.`;
  return null;
}

// A placeholder's fallback ({{x|y}}) would make an address from text: not allowed.
const withoutFallback = (code: string) => code.replace(/\|[^}]*\}\}$/, "}}");

function ChipsInput({
  id,
  label,
  target,
  copies,
  onChange,
  disabled,
  allowVariables,
}: {
  id: string;
  label: string;
  target: "cc" | "bcc";
  copies: Copies;
  onChange: (next: Copies) => void;
  disabled?: boolean;
  allowVariables: boolean;
}) {
  const [text, setText] = React.useState("");
  const [problem, setProblem] = React.useState<string | null>(null);
  const values = copies[target];

  function add(raw: string) {
    const entry = raw.trim().replace(/[,;]$/, "").trim();
    if (!entry) return true;
    const issue = copyEntryProblem(entry, copies, target, allowVariables);
    setProblem(issue);
    if (issue) return false;
    onChange({ ...copies, [target]: [...values, entry] });
    setText("");
    return true;
  }

  return (
    <div>
      <div className="flex min-h-10 flex-wrap items-center gap-1 rounded-md border border-slate-200 bg-white px-2 py-1 focus-within:ring-2 focus-within:ring-brand-600">
        <label htmlFor={id} className="pr-1 text-sm font-semibold text-slate-700">
          {label}
        </label>
        {values.map((value) => (
          <span
            key={value}
            className="inline-flex items-center gap-1 rounded bg-slate-100 px-2 py-0.5 text-xs text-slate-800"
          >
            {value}
            {!disabled ? (
              <button
                type="button"
                aria-label={`Remove ${value} from ${label}`}
                onClick={() => onChange({ ...copies, [target]: values.filter((v) => v !== value) })}
                className="text-slate-500 hover:text-slate-900"
              >
                <X className="h-3 w-3" aria-hidden="true" />
              </button>
            ) : null}
          </span>
        ))}
        {!disabled ? (
          <input
            id={id}
            value={text}
            onChange={(event) => {
              setText(event.target.value);
              setProblem(null);
            }}
            onKeyDown={(event) => {
              if (event.key === "Enter" || event.key === "," || event.key === ";") {
                event.preventDefault();
                add(text);
              } else if (event.key === "Backspace" && !text && values.length) {
                onChange({ ...copies, [target]: values.slice(0, -1) });
              }
            }}
            onBlur={() => add(text)}
            placeholder={values.length ? "" : "name@company.com"}
            aria-invalid={problem ? true : undefined}
            aria-describedby={problem ? `${id}-problem` : undefined}
            className="h-8 min-w-[10rem] flex-1 bg-transparent px-1 text-sm outline-none"
          />
        ) : null}
        {allowVariables && !disabled ? (
          <VariablePicker
            label={`Insert variable in ${label}`}
            onInsert={(code) => add(withoutFallback(code))}
          />
        ) : null}
      </div>
      {problem ? (
        <p id={`${id}-problem`} role="alert" className="mt-1 text-xs text-red-600">
          {problem}
        </p>
      ) : null}
    </div>
  );
}

export function CcBccFields({
  idPrefix,
  copies,
  onChange,
  disabled,
  allowVariables = true,
}: {
  idPrefix: string;
  copies: Copies;
  onChange: (next: Copies) => void;
  disabled?: boolean;
  allowVariables?: boolean;
}) {
  return (
    <div className="space-y-2">
      <ChipsInput
        id={`${idPrefix}-cc`}
        label="CC"
        target="cc"
        copies={copies}
        onChange={onChange}
        disabled={disabled}
        allowVariables={allowVariables}
      />
      <ChipsInput
        id={`${idPrefix}-bcc`}
        label="BCC"
        target="bcc"
        copies={copies}
        onChange={onChange}
        disabled={disabled}
        allowVariables={allowVariables}
      />
    </div>
  );
}

// ADR-0027 D7/D8: what copying people changes for limits, opens and unsubscribes.
export function CopiesNotes({ recipients }: { recipients: number }) {
  return (
    <ul className="list-disc space-y-1 pl-5 text-xs text-slate-500">
      {recipients > 1 ? (
        <li>
          Each email counts as {recipients} recipients toward the mailbox limit and needs that
          many free sends at once, so it may wait longer on a busy mailbox.
        </li>
      ) : null}
      <li>
        Opens from CC/BCC recipients are counted as the lead&apos;s opens. If a CC/BCC
        recipient unsubscribes, the lead is unsubscribed.
      </li>
      <li>
        A variable that is empty or not an email address for a lead is left out for that lead.
        Suppressed addresses and other leads of this campaign are never copied.
      </li>
    </ul>
  );
}
