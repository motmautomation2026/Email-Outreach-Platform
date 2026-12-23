"use client";

import * as React from "react";

import {
  BUTTON_CORNERS,
  BUTTON_SIZES,
  cleanButton,
  type ButtonOptions,
} from "@/components/email-editor/email-button";
import { normalizeLinkUrl } from "@/components/email-editor/email-html";

// The I-99 button options form, shared by both email editors.
export function ButtonForm({
  initial,
  submitLabel,
  onSubmit,
}: {
  initial: ButtonOptions;
  submitLabel: string;
  onSubmit: (options: ButtonOptions) => void;
}) {
  const [form, setForm] = React.useState<ButtonOptions>(initial);
  const [error, setError] = React.useState<string | null>(null);
  const set = (patch: Partial<ButtonOptions>) => setForm((prev) => ({ ...prev, ...patch }));

  return (
    <form
      className="space-y-2"
      onSubmit={(event) => {
        event.preventDefault();
        const href = normalizeLinkUrl(form.href);
        if (!form.text.trim()) {
          setError("Enter the button text.");
          return;
        }
        if (!href) {
          setError("Enter a web address (https://…) or an email link (mailto:…).");
          return;
        }
        onSubmit(cleanButton({ ...form, href }));
      }}
    >
      <label className="block text-xs font-medium text-slate-600">
        Button text
        <input
          value={form.text}
          onChange={(event) => set({ text: event.target.value })}
          placeholder="Book a call"
          className="mt-1 h-8 w-full rounded-md border border-slate-200 px-2 text-sm"
        />
      </label>
      <label className="block text-xs font-medium text-slate-600">
        Button link
        <input
          value={form.href}
          onChange={(event) => set({ href: event.target.value })}
          placeholder="https://example.com"
          className="mt-1 h-8 w-full rounded-md border border-slate-200 px-2 text-sm"
        />
      </label>
      <div className="grid grid-cols-2 gap-2">
        <label className="block text-xs font-medium text-slate-600">
          Button colour
          <input
            type="color"
            value={form.bg}
            onChange={(event) => set({ bg: event.target.value })}
            className="mt-1 h-8 w-full cursor-pointer rounded-md border border-slate-200"
          />
        </label>
        <label className="block text-xs font-medium text-slate-600">
          Text colour
          <input
            type="color"
            value={form.color}
            onChange={(event) => set({ color: event.target.value })}
            className="mt-1 h-8 w-full cursor-pointer rounded-md border border-slate-200"
          />
        </label>
        <label className="block text-xs font-medium text-slate-600">
          Size
          <select
            value={form.padding}
            onChange={(event) => set({ padding: event.target.value })}
            className="mt-1 h-8 w-full rounded-md border border-slate-200 bg-white px-1 text-sm"
          >
            {BUTTON_SIZES.map((size) => (
              <option key={size.value} value={size.value}>
                {size.label}
              </option>
            ))}
          </select>
        </label>
        <label className="block text-xs font-medium text-slate-600">
          Corners
          <select
            value={String(form.radius)}
            onChange={(event) => set({ radius: Number(event.target.value) })}
            className="mt-1 h-8 w-full rounded-md border border-slate-200 bg-white px-1 text-sm"
          >
            {BUTTON_CORNERS.map((corner) => (
              <option key={corner.value} value={corner.value}>
                {corner.label}
              </option>
            ))}
          </select>
        </label>
      </div>
      {error ? <p className="text-xs text-red-600">{error}</p> : null}
      <div className="flex justify-end">
        <button type="submit" className="h-8 rounded-md bg-slate-900 px-3 text-xs font-medium text-white">
          {submitLabel}
        </button>
      </div>
    </form>
  );
}
