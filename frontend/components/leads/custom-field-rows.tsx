"use client";

import { Plus, X } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";

export type CustomFieldRow = {
  key: string;
  value: string;
  // The stored value, kept so an untouched number/boolean/object is saved as-is
  // instead of being turned into text.
  original?: unknown;
};

// The backend accepts 16KB of custom fields, but campaign capture freezes them
// together with every other lead field into frozen_variables, which is also
// capped at 16KB (0003 CHECK). Half leaves room for the rest of the lead.
export const CUSTOM_FIELDS_MAX_BYTES = 8192;

function asText(value: unknown): string {
  if (value === null || value === undefined) return "";
  return typeof value === "object" ? JSON.stringify(value) : String(value);
}

export function rowsFromFields(fields: Record<string, unknown> | undefined): CustomFieldRow[] {
  return Object.entries(fields ?? {}).map(([key, value]) => ({
    key,
    value: asText(value),
    original: value,
  }));
}

export function fieldsFromRows(rows: CustomFieldRow[]): Record<string, unknown> {
  const fields: Record<string, unknown> = {};
  for (const row of rows) {
    const key = row.key.trim();
    if (!key) continue;
    const unchanged = row.original !== undefined && row.value === asText(row.original);
    fields[key] = unchanged ? row.original : row.value;
  }
  return fields;
}

export function sameFields(a: Record<string, unknown>, b: Record<string, unknown>): boolean {
  const keys = Object.keys(a);
  return (
    keys.length === Object.keys(b).length &&
    keys.every((key) => key in b && JSON.stringify(a[key]) === JSON.stringify(b[key]))
  );
}

// Mirrors the server's rules (object, <= limit) before a round trip; the server
// stays the authority.
export function customFieldsError(rows: CustomFieldRow[]): string | null {
  const seen = new Set<string>();
  for (const row of rows) {
    const key = row.key.trim();
    if (!key) {
      if (row.value.trim()) return "Every custom field needs a name.";
      continue;
    }
    if (seen.has(key)) return `Custom field "${key}" is listed twice.`;
    seen.add(key);
  }
  const bytes = new TextEncoder().encode(JSON.stringify(fieldsFromRows(rows))).length;
  if (bytes > CUSTOM_FIELDS_MAX_BYTES) {
    return `Custom fields are too large (${Math.ceil(bytes / 1024)} KB, maximum 8 KB).`;
  }
  return null;
}

export function CustomFieldRows({
  rows,
  onChange,
  disabled,
  error,
}: {
  rows: CustomFieldRow[];
  onChange: (rows: CustomFieldRow[]) => void;
  disabled?: boolean;
  error?: string | null;
}) {
  function update(index: number, patch: Partial<CustomFieldRow>) {
    onChange(rows.map((row, i) => (i === index ? { ...row, ...patch } : row)));
  }

  return (
    <fieldset className="space-y-3">
      <legend className="text-xs font-semibold uppercase tracking-normal text-slate-500">
        Custom fields
      </legend>
      <p className="text-xs text-slate-500">
        Use letters, numbers and _ in the name to use it in emails as{" "}
        <code>{"{{custom.name}}"}</code>.
      </p>
      {rows.map((row, index) => (
        <div key={index} className="flex items-center gap-2">
          <Input
            aria-label={`Custom field ${index + 1} name`}
            placeholder="Name"
            value={row.key}
            onChange={(event) => update(index, { key: event.target.value })}
            disabled={disabled}
          />
          <Input
            aria-label={`Custom field ${index + 1} value`}
            placeholder="Value"
            value={row.value}
            onChange={(event) => update(index, { value: event.target.value })}
            disabled={disabled}
          />
          <Button
            type="button"
            variant="ghost"
            aria-label={`Remove custom field ${index + 1}`}
            disabled={disabled}
            onClick={() => onChange(rows.filter((_, i) => i !== index))}
          >
            <X className="h-4 w-4" aria-hidden="true" />
          </Button>
        </div>
      ))}
      {error ? (
        <p role="alert" className="text-sm text-red-600">
          {error}
        </p>
      ) : null}
      <Button
        type="button"
        variant="outline"
        disabled={disabled}
        onClick={() => onChange([...rows, { key: "", value: "" }])}
      >
        <Plus className="h-4 w-4" aria-hidden="true" />
        Add custom field
      </Button>
    </fieldset>
  );
}
