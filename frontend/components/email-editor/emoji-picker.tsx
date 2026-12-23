"use client";

import * as React from "react";
import { Smile } from "lucide-react";

import { Popover } from "@/components/ui/popover";

// A short local list (no network, no dependency): the emoji used in business
// email. Rendered by the reader's own emoji font.
export const EMAIL_EMOJI = [
  "😀", "😊", "🙂", "😉", "😄", "😅", "🤝", "👋", "🙏", "👍", "👏", "🙌", "💪", "🤔", "😎", "🥳",
  "✅", "☑️", "✔️", "❌", "⚠️", "❗", "❓", "💡", "📌", "📍", "🔥", "⭐", "✨", "🎉", "🎯", "🚀",
  "📈", "📉", "📊", "💰", "💼", "🏆", "🛠️", "⚙️", "🔒", "🔑", "📅", "⏰", "⏳", "📞", "📧", "✉️",
  "📎", "📝", "📄", "🔗", "👉", "👇", "➡️", "▶️", "🌍", "🏢", "🏭", "🚚", "📦", "🛒", "☕", "❤️",
];

export function EmojiPicker({ onPick, disabled }: { onPick: (emoji: string) => void; disabled?: boolean }) {
  return (
    <Popover
      label="Emoji"
      className="w-72 p-2"
      trigger={({ toggle, ariaProps }) => (
        <button
          type="button"
          aria-label="Emoji"
          title="Emoji"
          disabled={disabled}
          onMouseDown={(event) => event.preventDefault()}
          onClick={toggle}
          {...ariaProps}
          className="inline-flex h-8 w-8 items-center justify-center rounded-md text-slate-600 hover:bg-slate-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand-600 disabled:pointer-events-none disabled:opacity-40"
        >
          <Smile className="h-4 w-4" aria-hidden="true" />
        </button>
      )}
    >
      {(close) => (
        <div className="grid grid-cols-8 gap-0.5" role="listbox" aria-label="Emoji">
          {EMAIL_EMOJI.map((emoji) => (
            <button
              key={emoji}
              type="button"
              role="option"
              aria-selected={false}
              aria-label={emoji}
              onMouseDown={(event) => event.preventDefault()}
              onClick={() => {
                onPick(emoji);
                close();
              }}
              className="h-8 w-8 rounded text-lg leading-none hover:bg-slate-100"
            >
              {emoji}
            </button>
          ))}
        </div>
      )}
    </Popover>
  );
}
