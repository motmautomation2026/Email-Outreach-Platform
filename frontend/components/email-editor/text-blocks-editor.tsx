"use client";

import * as React from "react";

import {
  encodeBlockText,
  insertAtCursor,
  listTextBlocks,
  type TextBlock,
} from "@/components/email-editor/email-html";

export type TextBlocksEditorHandle = {
  // Insert at the caret of the text box last focused (variable picker).
  insert: (text: string) => void;
};

type Props = {
  value: string;
  onChange: (html: string) => void;
  readOnly?: boolean;
};

// "Edit text" for HTML-mode emails (I-98): one box per visible text run of the
// source. An edit replaces only that run's bytes, so the layout never changes.
// The list is a snapshot with offsets moved along as runs change length, so a
// box emptied while typing keeps its place; it is re-read when the HTML changes
// from elsewhere.
export const TextBlocksEditor = React.forwardRef<TextBlocksEditorHandle, Props>(
  function TextBlocksEditor({ value, onChange, readOnly = false }, ref) {
    const [state, setState] = React.useState(() => ({ html: value, blocks: listTextBlocks(value) }));
    const blocks = state.html === value ? state.blocks : listTextBlocks(value);
    if (state.html !== value) setState({ html: value, blocks });
    const focused = React.useRef<{ index: number; el: HTMLTextAreaElement } | null>(null);

    function edit(index: number, text: string) {
      const block = blocks[index];
      const encoded = encodeBlockText(text);
      const html = value.slice(0, block.start) + encoded + value.slice(block.end);
      const delta = encoded.length - (block.end - block.start);
      const next = blocks.map((b, i) =>
        i < index ? b : i === index ? { start: b.start, end: b.start + encoded.length, text } : { ...b, start: b.start + delta, end: b.end + delta },
      );
      setState({ html, blocks: next });
      onChange(html);
    }

    React.useImperativeHandle(ref, () => ({
      insert(text) {
        const target = focused.current;
        if (readOnly || !target || !blocks[target.index]) return;
        const { el, index } = target;
        const result = insertAtCursor(blocks[index].text, el.selectionStart, el.selectionEnd, text);
        edit(index, result.value);
        requestAnimationFrame(() => {
          el.focus();
          el.setSelectionRange(result.caret, result.caret);
        });
      },
    }));

    if (blocks.length === 0) {
      return <p className="p-3 text-sm text-slate-500">This email has no text to edit.</p>;
    }
    return (
      <div className="max-h-[28rem] space-y-2 overflow-y-auto rounded-b-md p-3">
        <p className="text-xs text-slate-500">
          Change the words here; the layout stays exactly as it is.
        </p>
        {blocks.map((block: TextBlock, index) => (
          <textarea
            key={index}
            aria-label={`Text ${index + 1}`}
            value={block.text}
            readOnly={readOnly}
            rows={Math.min(6, Math.max(1, Math.ceil(block.text.length / 70)))}
            onFocus={(event) => (focused.current = { index, el: event.currentTarget })}
            onChange={(event) => edit(index, event.target.value)}
            className="block w-full resize-y rounded-md border border-slate-200 px-2 py-1.5 text-sm text-slate-800 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand-600"
          />
        ))}
      </div>
    );
  },
);
