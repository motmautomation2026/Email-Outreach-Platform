"use client";

// I-100 / ADR-0029: one email editor, no modes. The body is edited as a
// document in a sandboxed iframe (the browser's own editing), with a toolbar
// below it; </> shows the stored HTML itself. What is not edited stays byte for
// byte (html-document.ts).

import * as React from "react";
import {
  AlignCenter,
  AlignLeft,
  AlignRight,
  Bold,
  Code2,
  Eraser,
  Eye,
  EyeOff,
  Italic,
  Link2,
  List,
  ListOrdered,
  MailMinus,
  Monitor,
  RectangleHorizontal,
  Smartphone,
  Sparkles,
  Type,
  Underline,
  Zap,
} from "lucide-react";

import { UploadButtons } from "@/components/campaigns/sequence/attachments-bar";
import { ButtonForm } from "@/components/email-editor/button-form";
import { cleanEmailHtml } from "@/components/email-editor/clean-html";
import { BUTTON_DEFAULTS, buttonMarkup } from "@/components/email-editor/email-button";
import {
  cidToPreviewHtml,
  clipboardFragment,
  EMAIL_FONT_SIZES,
  EMAIL_FONTS,
  insertAtCursor,
  mapMergeTags,
  normalizeLinkUrl,
} from "@/components/email-editor/email-html";
import {
  clampWidth,
  EMAIL_ICON_MAX_WIDTH,
  EMAIL_IMAGE_MAX_WIDTH,
  EMAIL_IMAGE_MIN_WIDTH,
  setImageWidth,
} from "@/components/email-editor/email-image";
import { EmojiPicker } from "@/components/email-editor/emoji-picker";
import { HtmlCodeEditor } from "@/components/email-editor/html-code-editor";
import {
  emailBaseCss,
  encodeText,
  loadEmail,
  SELECTED_ATTR,
  serializeEmail,
  showImages,
  type EmailSession,
} from "@/components/email-editor/html-document";
import type { EmailBodyEditorHandle } from "@/components/email-editor/rich-text-editor";
import { VariablePicker } from "@/components/email-editor/variable-picker";
import { Popover } from "@/components/ui/popover";
import { cn } from "@/lib/utils";

export const UNSUBSCRIBE_LINK_HTML = '<a href="{{unsubscribe_link}}">Unsubscribe</a>';
// Inserted images are blocks, styled when inserted (I-99), so nothing depends
// on a send-time transform.
const BLOCK_IMAGE_STYLE = "display:block;max-width:100%;height:auto;border:0";
const LOGO_MAX_WIDTH = 200;
const IMAGE_PRESETS = [
  ["Small", 150],
  ["Medium", 300],
  ["Large", 600],
] as const;
// Typing never waits for a save: the body is serialized once typing pauses
// and when the editor loses focus (before a click on Save lands).
const COMMIT_DELAY_MS = 250;

// Body children that already make the first line a block.
const BLOCKS = "p, div, li, ul, ol, table, img, hr, h1, h2, h3, h4, h5, h6, blockquote, center, pre";

// What a body or line without text can still show.
const VISIBLE = "img, table, hr";

const isBlankBody = (d: Document) => !d.body.textContent?.trim() && !d.body.querySelector(VISIBLE);

// The outermost line block around `node` that shows nothing, or null.
function blankLine(node: Node): Element | null {
  let found: Element | null = null;
  let el = node.nodeType === 1 ? (node as Element) : node.parentElement;
  for (; el && !/^(BODY|T[DH]|LI)$/.test(el.tagName); el = el.parentElement) {
    if (el.textContent?.trim() || el.querySelector(VISIBLE)) break;
    if (/^(P|DIV|H[1-6])$/.test(el.tagName)) found = el;
  }
  return found;
}

// Only inside the editor's own document, next to emailBaseCss; never part of
// the saved HTML. Nothing here may change the email's spacing. An empty <p> is
// one line high, as the preview and the sent email show it (I-83 adds a <br>);
// an empty <div> has no height there, so none here.
const EDITOR_CSS = `
body{min-height:calc(100vh - 32px)}
body:focus{outline:none}
p:not(:has(*)){min-height:1lh}
img[${SELECTED_ATTR}]{outline:2px solid #4f46e5;outline-offset:1px}
`;

type Props = {
  value: string;
  onChange: (html: string) => void;
  readOnly?: boolean;
  placeholder?: string;
  // content id -> temporary display URL of uploaded inline images.
  imageUrls?: Record<string, string>;
  uploading?: boolean;
  // Hyper-personalized reference emails take no inline images and no
  // unsubscribe placeholder (each lead's email is written from them).
  imagesDisabled?: boolean;
  unsubscribeDisabled?: boolean;
  onFile: (file: File, disposition: "ATTACHMENT" | "INLINE") => void;
  previewOpen: boolean;
  onPreviewToggle: () => void;
  // Placed after the editor's own tools (the template picker).
  extraTools?: React.ReactNode;
  id?: string;
};

const iconButton =
  "inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-md text-slate-600 hover:bg-slate-100 hover:text-slate-900 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand-600 disabled:pointer-events-none disabled:opacity-40";

function ToolButton({
  label,
  active,
  disabled,
  onClick,
  children,
}: {
  label: string;
  active?: boolean;
  disabled?: boolean;
  onClick: () => void;
  children: React.ReactNode;
}) {
  return (
    <button
      type="button"
      aria-label={label}
      title={label}
      aria-pressed={active}
      disabled={disabled}
      // Keep the editor's selection.
      onMouseDown={(event) => event.preventDefault()}
      onClick={onClick}
      className={cn(iconButton, active && "bg-brand-50 text-brand-700")}
    >
      {children}
    </button>
  );
}

function Divider() {
  return <span className="mx-0.5 h-5 w-px shrink-0 bg-slate-200" aria-hidden="true" />;
}

function PopoverTool({
  label,
  icon,
  disabled,
  className = "w-72",
  children,
}: {
  label: string;
  icon: React.ReactNode;
  disabled?: boolean;
  className?: string;
  children: (close: () => void) => React.ReactNode;
}) {
  return (
    <Popover
      label={label}
      align="start"
      className={className}
      trigger={({ toggle, ariaProps }) => (
        <button
          type="button"
          aria-label={label}
          title={label}
          disabled={disabled}
          onMouseDown={(event) => event.preventDefault()}
          onClick={toggle}
          {...ariaProps}
          className={iconButton}
        >
          {icon}
        </button>
      )}
    >
      {children}
    </Popover>
  );
}

const shownImageWidth = (img: HTMLImageElement) =>
  Number(img.getAttribute("width")) || Math.round(img.getBoundingClientRect().width);

function ImageSizeBar({ image, onResize }: { image: HTMLImageElement; onResize: (width: number) => void }) {
  const width = shownImageWidth(image);
  const [text, setText] = React.useState(String(width));
  React.useEffect(() => setText(String(width)), [image, width]);
  const apply = () => {
    if (text === String(width)) return;
    const typed = Number.parseInt(text, 10);
    const next = typed > 0 ? clampWidth(typed) : width;
    setText(String(next));
    if (next !== width) onResize(next);
  };
  // 1 is the placeholder of an upload whose display URL has not arrived.
  const presets = [...IMAGE_PRESETS, ["Original", image.naturalWidth] as const];
  return (
    <div
      role="group"
      aria-label="Image size"
      className="flex flex-wrap items-center gap-1 border-t border-slate-200 px-3 py-1.5 text-xs text-slate-600"
    >
      <span className="mr-1">Image size</span>
      {presets.map(([label, size]) => (
        <button
          key={label}
          type="button"
          disabled={size <= 1}
          aria-pressed={clampWidth(size) === width}
          title={size > 1 ? `${clampWidth(size)} px wide` : undefined}
          onClick={() => onResize(size)}
          className="h-7 rounded-md px-2 font-medium hover:bg-slate-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand-600 disabled:opacity-40 aria-pressed:bg-brand-50 aria-pressed:text-brand-700"
        >
          {label}
        </button>
      ))}
      <input
        type="number"
        aria-label="Width in pixels"
        min={EMAIL_IMAGE_MIN_WIDTH}
        max={EMAIL_IMAGE_MAX_WIDTH}
        value={text}
        onChange={(event) => setText(event.target.value)}
        onBlur={apply}
        onKeyDown={(event) => {
          if (event.key !== "Enter") return;
          event.preventDefault();
          apply();
        }}
        className="h-7 w-16 rounded-md border border-slate-200 px-1.5"
      />
      px
    </div>
  );
}

function escapeAttr(value: string) {
  return value.replace(/&/g, "&amp;").replace(/"/g, "&quot;").replace(/</g, "&lt;");
}

export const DocumentEmailEditor = React.forwardRef<EmailBodyEditorHandle, Props>(
  function DocumentEmailEditor(
    {
      value,
      onChange,
      readOnly = false,
      placeholder = "Write your email…",
      imageUrls,
      uploading = false,
      imagesDisabled = false,
      unsubscribeDisabled = false,
      onFile,
      previewOpen,
      onPreviewToggle,
      extraTools,
      id,
    },
    ref,
  ) {
    const frameRef = React.useRef<HTMLIFrameElement>(null);
    const wrapRef = React.useRef<HTMLDivElement>(null);
    const sourceRef = React.useRef<HTMLTextAreaElement>(null);
    const sessionRef = React.useRef<EmailSession | null>(null);
    // The HTML the iframe shows: what was loaded or last reported. A `value`
    // equal to it is the echo of our own onChange, not a reason to reload.
    const shownRef = React.useRef<string | null>(null);
    const timerRef = React.useRef<number | undefined>(undefined);
    const rangeRef = React.useRef<Range | null>(null);
    // The body before and after our last direct insertion (paste, button,
    // image…), which the browser's own undo does not know about.
    const undoRef = React.useRef<{ before: string; after: string } | null>(null);
    const onChangeRef = React.useRef(onChange);
    onChangeRef.current = onChange;
    const urlsRef = React.useRef(imageUrls ?? {});
    urlsRef.current = imageUrls ?? {};
    const readOnlyRef = React.useRef(readOnly);
    readOnlyRef.current = readOnly;
    const valueRef = React.useRef(value);
    valueRef.current = value;

    const [codeView, setCodeView] = React.useState(false);
    const [width, setWidth] = React.useState<"desktop" | "mobile">("desktop");
    const [image, setImage] = React.useState<HTMLImageElement | null>(null);
    const [, setLayoutTick] = React.useState(0);
    // Where the placeholder is drawn over the frame, or null when the body has
    // content. It lives in this page, never in the editable document, so it
    // takes no space and never holds the caret.
    const [hint, setHint] = React.useState<{ top: number; left: number } | null>(null);
    // The value as loaded, when its body was blank: a body emptied again goes
    // back to exactly it (so an untouched empty step stays unchanged).
    const blankRef = React.useRef<string | null>(null);
    const [cleanPreview, setCleanPreview] = React.useState<string | null>(null);
    const [undoClean, setUndoClean] = React.useState<string | null>(null);
    const [linkError, setLinkError] = React.useState<string | null>(null);

    const doc = () => frameRef.current?.contentDocument ?? null;

    const commit = React.useCallback(() => {
      window.clearTimeout(timerRef.current);
      const d = doc();
      const session = sessionRef.current;
      if (!d?.body || !session) return;
      const html = markEmpty(d) && blankRef.current !== null ? blankRef.current : serializeEmail(d, session);
      if (html === shownRef.current) return;
      shownRef.current = html;
      onChangeRef.current(html);
    }, []);

    const commitSoon = React.useCallback(() => {
      window.clearTimeout(timerRef.current);
      timerRef.current = window.setTimeout(commit, COMMIT_DELAY_MS);
    }, [commit]);

    function markEmpty(d: Document): boolean {
      const empty = isBlankBody(d);
      const frame = frameRef.current;
      if (!empty || !frame) {
        setHint(null);
        return empty;
      }
      // On the first line's text: the first block's box, or (no block yet) the
      // body's padding, where the seeded <p> will put it.
      const style = d.defaultView?.getComputedStyle(d.body);
      const first = d.body.firstElementChild?.getBoundingClientRect();
      const top = first ? first.top : parseFloat(style?.paddingTop || "0");
      const left = first ? first.left : parseFloat(style?.paddingLeft || "0");
      setHint({ top: frame.offsetTop + top, left: frame.offsetLeft + left });
      return empty;
    }

    // An empty body gets its first <p> as soon as it is focused or emptied,
    // so the caret, the placeholder and the first typed line share one line
    // and the first line is a <p> like every other (I-83).
    function seedParagraph(d: Document) {
      if (readOnlyRef.current || d.body.querySelector(BLOCKS)) return;
      // A stored body without blocks (e.g. "Hi<br>there") is never rewrapped;
      // only one that was blank when opened gets its first <p>.
      if (d.body.textContent?.trim() && blankRef.current === null) return;
      const sel = d.getSelection();
      const anchor = sel?.rangeCount ? sel.getRangeAt(0) : null;
      const at = anchor && d.body.contains(anchor.startContainer) && anchor.startContainer !== d.body
        ? { node: anchor.startContainer, offset: anchor.startOffset }
        : null;
      const p = d.createElement("p");
      if (d.body.textContent?.trim()) {
        // Text typed straight into the body (WebKit types before it can be
        // seeded): it moves into the <p>, the caret stays in it.
        while (d.body.firstChild) p.appendChild(d.body.firstChild);
      } else {
        d.body.textContent = "";
        p.appendChild(d.createElement("br"));
      }
      d.body.appendChild(p);
      const range = d.createRange();
      if (at && p.contains(at.node)) range.setStart(at.node, at.offset);
      else range.setStart(p, 0);
      range.collapse(true);
      sel?.removeAllRanges();
      sel?.addRange(range);
    }

    // (Re)load `html` into the iframe. document.open() drops all listeners, so
    // they are attached again every time.
    const load = React.useCallback(
      (html: string) => {
        const d = doc();
        if (!d) return;
        window.clearTimeout(timerRef.current);
        sessionRef.current = loadEmail(d, html, urlsRef.current);
        shownRef.current = html;
        rangeRef.current = null;
        blankRef.current = null;
        setImage(null);
        // The base first, like in the preview: the email's own styles win.
        const addStyle = (name: string, css: string) => {
          const style = d.createElement("style");
          style.setAttribute("data-outly-editor", name);
          style.textContent = css;
          return style;
        };
        const base = emailBaseCss(html);
        if (base) d.head.prepend(addStyle("base", base));
        d.head.appendChild(addStyle("tools", EDITOR_CSS));
        d.body.contentEditable = readOnlyRef.current ? "false" : "true";
        d.body.setAttribute("role", "textbox");
        d.body.setAttribute("aria-multiline", "true");
        d.body.setAttribute("aria-label", "Email body");
        d.body.setAttribute("aria-placeholder", placeholder);
        if (markEmpty(d)) blankRef.current = html;
        try {
          d.execCommand?.("defaultParagraphSeparator", false, "p"); // I-83: <p> lines
        } catch {
          // Not supported (jsdom): Enter then makes the browser's default.
        }
        d.addEventListener("input", () => {
          setImage(null);
          if (d.hasFocus()) seedParagraph(d);
          markEmpty(d);
          commitSoon();
        });
        const onFocus = () => {
          if (d.activeElement !== d.body) return;
          seedParagraph(d);
          markEmpty(d);
        };
        d.body.addEventListener("focus", onFocus);
        // WebKit: the body is already the frame's active element, so a click
        // only focuses the window.
        d.defaultView?.addEventListener("focus", onFocus);
        d.addEventListener("beforeinput", (event) => {
          if ((event as InputEvent).inputType.startsWith("insert")) seedParagraph(d);
        });
        d.addEventListener("keydown", (event) => {
          const undo = undoRef.current;
          if (!undo || event.key.toLowerCase() !== "z" || !(event.ctrlKey || event.metaKey) || event.shiftKey) return;
          commit();
          if (shownRef.current !== undo.after) return; // edited since: the browser's undo
          event.preventDefault();
          undoRef.current = null;
          load(undo.before);
          onChangeRef.current(undo.before);
        });
        d.defaultView?.addEventListener("blur", commit);
        d.addEventListener("paste", (event) => onPaste(event as ClipboardEvent));
        d.addEventListener("selectionchange", () => {
          const sel = d.getSelection();
          if (sel?.rangeCount && d.body.contains(sel.getRangeAt(0).commonAncestorContainer)) {
            rangeRef.current = sel.getRangeAt(0).cloneRange();
          }
        });
        d.addEventListener("click", (event) => {
          const target = event.target as Element | null;
          if (target?.tagName === "IMG" && !readOnlyRef.current) selectImage(target as HTMLImageElement);
          else setImage(null);
        });
        d.addEventListener("scroll", () => setLayoutTick((n) => n + 1));
      },
      // eslint-disable-next-line react-hooks/exhaustive-deps
      [commit, commitSoon, placeholder],
    );

    // A value from outside (template, code view, conflict reload, a save that
    // the server changed) reloads the document; our own echo does not.
    React.useEffect(() => {
      if (value !== shownRef.current) load(value);
    }, [value, load]);

    React.useEffect(() => {
      const d = doc();
      if (d?.body) d.body.contentEditable = readOnly ? "false" : "true";
    }, [readOnly]);

    const urlsKey = JSON.stringify(imageUrls ?? {});
    React.useEffect(() => {
      const d = doc();
      if (d?.body) showImages(d, urlsRef.current);
    }, [urlsKey]);

    React.useEffect(() => () => window.clearTimeout(timerRef.current), []);

    // --- editing helpers --------------------------------------------------

    function focusEditor(): Document | null {
      const d = doc();
      if (!d || readOnlyRef.current) return null;
      frameRef.current?.contentWindow?.focus();
      const sel = d.getSelection();
      if (rangeRef.current && sel && !(sel.rangeCount && d.body.contains(sel.getRangeAt(0).commonAncestorContainer))) {
        sel.removeAllRanges();
        sel.addRange(rangeRef.current);
      }
      return d;
    }

    function exec(command: string, arg?: string): boolean {
      const d = focusEditor();
      if (!d) return false;
      let done = false;
      try {
        done = typeof d.execCommand === "function" && d.execCommand(command, false, arg);
      } catch {
        done = false;
      }
      commitSoon();
      return done;
    }

    // At the cursor (end of the body when there is none), into the DOM as
    // given. Not execCommand("insertHTML"): Chromium rewrites the inserted
    // inline styles (drops ones it thinks redundant, turns colours into rgb()),
    // measured on the I-99 button. Ctrl+Z right after restores the body.
    function insertHtml(html: string) {
      const d = focusEditor();
      if (!d) return;
      commit();
      const before = shownRef.current ?? "";
      const sel = d.getSelection();
      let range = sel?.rangeCount ? sel.getRangeAt(0) : null;
      if (!range || !d.body.contains(range.commonAncestorContainer)) {
        range = d.createRange();
        range.selectNodeContents(d.body);
        range.collapse(false);
      }
      const block = /<(p|div|table|ul|ol|h[1-6]|blockquote|center|hr)\b/i.test(html);
      const { startContainer, endContainer } = range;
      const wasBlank = blankLine(endContainer);
      range.deleteContents();
      if (isBlankBody(d)) {
        // Only the placeholder <p>, or everything was selected: replaced.
        d.body.textContent = "";
        range.selectNodeContents(d.body);
        if (!block) html = `<p>${html}</p>`;
      } else {
        // Deleting across lines leaves the first and last one as empty <p>s
        // (I-103). A block takes an empty line's place; text goes into it.
        const from = blankLine(startContainer);
        const to = blankLine(endContainer);
        if (to !== from && to !== wasBlank) to?.remove();
        if (block) from?.remove();
        else if (from && !from.contains(range.startContainer)) {
          range.setStart(startContainer, 0);
          range.collapse(true);
        }
      }
      // A block can't sit inside a paragraph (it would re-parse elsewhere):
      // it goes after that paragraph.
      if (block) {
        const start = range.startContainer;
        const host = start.nodeType === 1 ? (start as Element) : start.parentElement;
        const paragraph = host?.closest("p, h1, h2, h3, h4, h5, h6");
        if (paragraph && d.body.contains(paragraph)) {
          range.setStartAfter(paragraph);
          range.collapse(true);
        }
      }
      const fragment = range.createContextualFragment(html);
      const last = fragment.lastChild;
      range.insertNode(fragment);
      if (last) {
        range.setStartAfter(last);
        range.collapse(true);
        sel?.removeAllRanges();
        sel?.addRange(range);
      }
      commit();
      undoRef.current = { before, after: shownRef.current ?? "" };
    }

    function insertText(text: string) {
      if (!exec("insertText", text)) insertHtml(encodeText(text));
      else commit();
    }

    function onPaste(event: ClipboardEvent) {
      if (readOnlyRef.current) return;
      const data = event.clipboardData;
      const plain = data?.getData("text/plain") ?? "";
      // HTML source pasted as text counts as HTML too.
      const source = /^\s*<[!a-z][\s\S]*>\s*$/i.test(plain) && /<\/?[a-z][^>]*>/i.test(plain) ? plain : "";
      const html = data?.getData("text/html") || source;
      event.preventDefault();
      if (!html) {
        insertText(mapMergeTags(plain));
        return;
      }
      const d = doc();
      if (d && isBlankBody(d)) {
        // The paste is the whole email: keep it exactly, <head> and all.
        const whole = mapMergeTags(source || clipboardFragment(html));
        undoRef.current = { before: shownRef.current ?? "", after: whole };
        load(whole);
        onChangeRef.current(whole);
        return;
      }
      insertHtml(mapMergeTags(clipboardFragment(html)));
    }

    function selectImage(img: HTMLImageElement) {
      const d = img.ownerDocument;
      for (const other of Array.from(d.querySelectorAll(`img[${SELECTED_ATTR}]`))) {
        other.removeAttribute(SELECTED_ATTR);
      }
      img.setAttribute(SELECTED_ATTR, "");
      const range = d.createRange();
      range.selectNode(img); // Delete / Backspace removes it
      const sel = d.getSelection();
      sel?.removeAllRanges();
      sel?.addRange(range);
      setImage(img);
    }

    React.useEffect(() => {
      if (image) return;
      for (const img of Array.from(doc()?.querySelectorAll(`img[${SELECTED_ATTR}]`) ?? [])) {
        img.removeAttribute(SELECTED_ATTR);
      }
    }, [image]);

    function resizeImage(next: number) {
      if (!image) return;
      setImageWidth(image, next);
      setLayoutTick((n) => n + 1);
      commit();
    }

    function startResize(event: React.PointerEvent) {
      if (!image) return;
      event.preventDefault();
      const grip = event.currentTarget;
      const startX = event.clientX;
      const startWidth = image.getBoundingClientRect().width || Number(image.getAttribute("width")) || 240;
      const move = (e: Event) => {
        setImageWidth(image, startWidth + (e as PointerEvent).clientX - startX);
        setLayoutTick((n) => n + 1);
      };
      // Captured (I-107): over the iframe this page gets no pointer events, so
      // the release was missed and the drag went on, up to 600 px, on the way
      // to Save. Losing the capture is the one end of every drag.
      grip.setPointerCapture(event.pointerId);
      grip.addEventListener("pointermove", move);
      grip.addEventListener(
        "lostpointercapture",
        () => {
          grip.removeEventListener("pointermove", move);
          commit();
        },
        { once: true },
      );
    }

    React.useImperativeHandle(
      ref,
      () => ({
        insertImage(contentId, alt, displayUrl, naturalWidth) {
          if (readOnlyRef.current) return;
          const icon = naturalWidth !== undefined && naturalWidth < EMAIL_ICON_MAX_WIDTH;
          // Its own size, up to 600 px, or 200 px for a logo (I-107).
          const max = /logo/i.test(alt) ? LOGO_MAX_WIDTH : EMAIL_IMAGE_MAX_WIDTH;
          const w = String(Math.min(naturalWidth ?? max, max));
          const attrs = `alt="${escapeAttr(alt)}" width="${w}"${icon ? "" : ` style="${BLOCK_IMAGE_STYLE}"`}`;
          if (codeView) {
            const tag = `<img src="cid:${contentId}" ${attrs}>`;
            const el = sourceRef.current;
            const result = insertAtCursor(
              valueRef.current,
              el?.selectionStart ?? null,
              el?.selectionEnd ?? null,
              icon ? tag : `<p>${tag}</p>`,
            );
            onChangeRef.current(result.value);
            return;
          }
          urlsRef.current = displayUrl ? { ...urlsRef.current, [contentId]: displayUrl } : urlsRef.current;
          const shown = urlsRef.current[contentId] ?? "";
          const tag = `<img src="${escapeAttr(shown)}" data-outly-cid="${escapeAttr(contentId)}" ${attrs}>`;
          insertHtml(icon ? tag : `<p>${tag}</p>`);
        },
      }),
      // eslint-disable-next-line react-hooks/exhaustive-deps
      [codeView],
    );

    function toggleCode() {
      if (!codeView) commit();
      setImage(null);
      setCodeView((on) => !on);
    }

    // --- layout of the resize handle ---------------------------------------
    let handle: { left: number; top: number; width: number; height: number } | null = null;
    if (image && frameRef.current && wrapRef.current && image.isConnected) {
      const frame = frameRef.current.getBoundingClientRect();
      const wrap = wrapRef.current.getBoundingClientRect();
      const rect = image.getBoundingClientRect();
      handle = {
        left: frame.left - wrap.left + rect.left,
        top: frame.top - wrap.top + rect.top,
        width: rect.width,
        height: rect.height,
      };
    }

    const disabled = readOnly || codeView;

    return (
      <div className="rounded-md border border-slate-200 bg-white">
        <div ref={wrapRef} className="relative bg-slate-50">
          <iframe
            ref={frameRef}
            id={id}
            title="Email body"
            // Scripts in an email never run; the page edits it from outside.
            // (WebKit then delivers none of the page's listeners: I-101.)
            sandbox="allow-same-origin"
            className={cn(
              "block h-[26rem] w-full bg-white",
              width === "mobile" && "mx-auto w-[375px] border-x border-slate-200",
              codeView && "hidden",
            )}
          />
          {hint && !codeView ? (
            <div
              aria-hidden="true"
              className="pointer-events-none absolute select-none text-sm leading-normal text-slate-400"
              style={{ top: hint.top, left: hint.left, fontFamily: "Arial, Helvetica, sans-serif", fontSize: 14 }}
            >
              {placeholder}
            </div>
          ) : null}
          {handle ? (
            <div
              aria-hidden="true"
              className="pointer-events-none absolute border border-brand-600"
              style={{ left: handle.left, top: handle.top, width: handle.width, height: handle.height }}
            >
              <span
                title="Drag to resize"
                onPointerDown={startResize}
                className="pointer-events-auto absolute -bottom-1.5 -right-1.5 h-3 w-3 touch-none cursor-nwse-resize rounded-sm border border-white bg-brand-600"
              />
            </div>
          ) : null}
          {codeView ? (
            <HtmlCodeEditor
              ref={sourceRef}
              aria-label="HTML source"
              readOnly={readOnly}
              value={value}
              onChange={onChange}
              onPaste={(event) => {
                if (readOnly) return;
                const text = event.clipboardData.getData("text/plain");
                const mapped = mapMergeTags(text);
                if (mapped === text) return;
                event.preventDefault();
                const el = event.currentTarget;
                const result = insertAtCursor(value, el.selectionStart, el.selectionEnd, mapped);
                onChange(result.value);
                requestAnimationFrame(() => el.setSelectionRange(result.caret, result.caret));
              }}
              className="h-[26rem]"
            />
          ) : null}
        </div>
        {image && !disabled ? <ImageSizeBar image={image} onResize={resizeImage} /> : null}
        {undoClean !== null ? (
          <p className="flex items-center gap-2 border-t border-slate-200 bg-emerald-50 px-3 py-1.5 text-xs text-emerald-800">
            HTML cleaned.
            <button
              type="button"
              className="font-medium underline"
              onClick={() => {
                onChange(undoClean);
                setUndoClean(null);
              }}
            >
              Undo
            </button>
            <button type="button" className="ml-auto text-emerald-700" onClick={() => setUndoClean(null)}>
              Dismiss
            </button>
          </p>
        ) : null}
        <div
          role="toolbar"
          aria-label="Email tools"
          className="flex flex-wrap items-center gap-0.5 rounded-b-md border-t border-slate-200 px-2 py-1.5"
        >
          <PopoverTool label="Text formatting" icon={<Type className="h-4 w-4" aria-hidden="true" />} disabled={disabled}>
            {() => (
              <div className="space-y-2">
                <div className="flex gap-1.5">
                  <select
                    aria-label="Font"
                    defaultValue=""
                    onChange={(event) => {
                      if (event.target.value) {
                        exec("styleWithCSS", "true");
                        exec("fontName", event.target.value);
                        exec("styleWithCSS", "false");
                      }
                    }}
                    className="h-8 min-w-0 flex-1 rounded-md border border-slate-200 bg-white px-1.5 text-xs"
                  >
                    {EMAIL_FONTS.map((font) => (
                      <option key={font.label} value={font.value}>
                        {font.value ? font.label : "Font"}
                      </option>
                    ))}
                  </select>
                  <select
                    aria-label="Font size"
                    defaultValue=""
                    onChange={(event) => {
                      const px = event.target.value;
                      const d = doc();
                      if (!px || !d) return;
                      // execCommand only knows sizes 1-7: mark with 7, then turn
                      // the marks into pixel sizes.
                      exec("fontSize", "7");
                      for (const font of Array.from(d.body.querySelectorAll('font[size="7"]'))) {
                        const span = d.createElement("span");
                        span.style.fontSize = `${px}px`;
                        span.append(...Array.from(font.childNodes));
                        font.replaceWith(span);
                      }
                      commit();
                    }}
                    className="h-8 w-20 rounded-md border border-slate-200 bg-white px-1.5 text-xs"
                  >
                    <option value="">Size</option>
                    {EMAIL_FONT_SIZES.map((size) => (
                      <option key={size} value={size}>
                        {size}px
                      </option>
                    ))}
                  </select>
                  <label title="Text colour" className="relative inline-flex h-8 w-8 cursor-pointer items-center justify-center rounded-md border border-slate-200">
                    <span aria-hidden="true" className="text-sm font-semibold text-slate-700">A</span>
                    <input
                      type="color"
                      aria-label="Text colour"
                      defaultValue="#0f172a"
                      onChange={(event) => {
                        exec("styleWithCSS", "true");
                        exec("foreColor", event.target.value);
                        exec("styleWithCSS", "false");
                      }}
                      className="absolute inset-0 h-full w-full cursor-pointer opacity-0"
                    />
                  </label>
                </div>
                <div className="flex flex-wrap items-center gap-0.5">
                  <ToolButton label="Bold" onClick={() => exec("bold")}>
                    <Bold className="h-4 w-4" aria-hidden="true" />
                  </ToolButton>
                  <ToolButton label="Italic" onClick={() => exec("italic")}>
                    <Italic className="h-4 w-4" aria-hidden="true" />
                  </ToolButton>
                  <ToolButton label="Underline" onClick={() => exec("underline")}>
                    <Underline className="h-4 w-4" aria-hidden="true" />
                  </ToolButton>
                  <Divider />
                  <ToolButton label="Align left" onClick={() => exec("justifyLeft")}>
                    <AlignLeft className="h-4 w-4" aria-hidden="true" />
                  </ToolButton>
                  <ToolButton label="Align center" onClick={() => exec("justifyCenter")}>
                    <AlignCenter className="h-4 w-4" aria-hidden="true" />
                  </ToolButton>
                  <ToolButton label="Align right" onClick={() => exec("justifyRight")}>
                    <AlignRight className="h-4 w-4" aria-hidden="true" />
                  </ToolButton>
                  <Divider />
                  <ToolButton label="Bulleted list" onClick={() => exec("insertUnorderedList")}>
                    <List className="h-4 w-4" aria-hidden="true" />
                  </ToolButton>
                  <ToolButton label="Numbered list" onClick={() => exec("insertOrderedList")}>
                    <ListOrdered className="h-4 w-4" aria-hidden="true" />
                  </ToolButton>
                  <Divider />
                  <ToolButton label="Clear formatting" onClick={() => exec("removeFormat")}>
                    <Eraser className="h-4 w-4" aria-hidden="true" />
                  </ToolButton>
                </div>
              </div>
            )}
          </PopoverTool>
          <VariablePicker
            label="Insert variable in body"
            icon={<Zap className="h-4 w-4" aria-hidden="true" />}
            disabled={disabled}
            onInsert={insertText}
          />
          <PopoverTool label="Link" icon={<Link2 className="h-4 w-4" aria-hidden="true" />} disabled={disabled}>
            {(close) => (
              <form
                className="space-y-2"
                onSubmit={(event) => {
                  event.preventDefault();
                  const raw = new FormData(event.currentTarget).get("href");
                  const href = normalizeLinkUrl(typeof raw === "string" ? raw : "");
                  if (!href) {
                    setLinkError("Enter a web address (https://…) or an email link (mailto:…).");
                    return;
                  }
                  setLinkError(null);
                  const collapsed = rangeRef.current?.collapsed ?? true;
                  if (collapsed) {
                    insertHtml(`<a href="${escapeAttr(href)}">${encodeText(href.replace(/^mailto:/i, ""))}</a>`);
                  } else {
                    exec("createLink", href);
                    commit();
                  }
                  close();
                }}
              >
                <label className="block text-xs font-medium text-slate-600">
                  Link address
                  <input
                    name="href"
                    placeholder="https://example.com"
                    className="mt-1 h-8 w-full rounded-md border border-slate-200 px-2 text-sm"
                  />
                </label>
                <p className="text-xs text-slate-500">Select text first to turn it into a link.</p>
                {linkError ? <p className="text-xs text-red-600">{linkError}</p> : null}
                <div className="flex justify-between">
                  <button
                    type="button"
                    onClick={() => {
                      exec("unlink");
                      commit();
                      close();
                    }}
                    className="text-xs text-slate-500 hover:text-red-600"
                  >
                    Remove link
                  </button>
                  <button type="submit" className="h-8 rounded-md bg-slate-900 px-3 text-xs font-medium text-white">
                    Apply
                  </button>
                </div>
              </form>
            )}
          </PopoverTool>
          <UploadButtons
            only="INLINE"
            disabled={disabled}
            uploading={uploading}
            imagesDisabled={imagesDisabled}
            onFile={onFile}
          />
          <PopoverTool
            label="Button"
            icon={<RectangleHorizontal className="h-4 w-4" aria-hidden="true" />}
            disabled={disabled}
          >
            {(close) => (
              <ButtonForm
                initial={{ ...BUTTON_DEFAULTS, text: "" }}
                submitLabel="Insert button"
                onSubmit={(options) => {
                  insertHtml(buttonMarkup(options));
                  close();
                }}
              />
            )}
          </PopoverTool>
          <EmojiPicker disabled={disabled} onPick={insertText} />
          <ToolButton
            label="Insert unsubscribe link"
            disabled={disabled || unsubscribeDisabled}
            onClick={() => insertHtml(UNSUBSCRIBE_LINK_HTML)}
          >
            <MailMinus className="h-4 w-4" aria-hidden="true" />
          </ToolButton>
          <UploadButtons only="ATTACHMENT" disabled={readOnly} uploading={uploading} onFile={onFile} />
          <Divider />
          <ToolButton
            label="Clean HTML"
            disabled={readOnly || !value.trim()}
            onClick={() => {
              commit();
              setCleanPreview(cleanEmailHtml(valueRef.current));
            }}
          >
            <Sparkles className="h-4 w-4" aria-hidden="true" />
          </ToolButton>
          <ToolButton label={codeView ? "Back to the editor" : "Code view"} active={codeView} onClick={toggleCode}>
            <Code2 className="h-4 w-4" aria-hidden="true" />
          </ToolButton>
          <Divider />
          <ToolButton label="Desktop width" active={width === "desktop"} onClick={() => setWidth("desktop")}>
            <Monitor className="h-4 w-4" aria-hidden="true" />
          </ToolButton>
          <ToolButton label="Mobile width" active={width === "mobile"} onClick={() => setWidth("mobile")}>
            <Smartphone className="h-4 w-4" aria-hidden="true" />
          </ToolButton>
          <button
            type="button"
            onClick={() => {
              commit();
              onPreviewToggle();
            }}
            aria-pressed={previewOpen}
            className="ml-1 inline-flex h-8 items-center gap-1.5 rounded-md px-2 text-xs font-medium text-slate-700 hover:bg-slate-100"
          >
            {previewOpen ? (
              <EyeOff className="h-4 w-4" aria-hidden="true" />
            ) : (
              <Eye className="h-4 w-4" aria-hidden="true" />
            )}
            {previewOpen ? "Hide preview" : "Preview"}
          </button>
          {extraTools ? <span className="ml-auto flex items-center">{extraTools}</span> : null}
        </div>
        {cleanPreview !== null ? (
          <CleanPreview
            before={value}
            after={cleanPreview}
            imageUrls={imageUrls ?? {}}
            onCancel={() => setCleanPreview(null)}
            onApply={() => {
              setUndoClean(value);
              onChange(cleanPreview);
              setCleanPreview(null);
            }}
          />
        ) : null}
      </div>
    );
  },
);

function CleanPreview({
  before,
  after,
  imageUrls,
  onCancel,
  onApply,
}: {
  before: string;
  after: string;
  imageUrls: Record<string, string>;
  onCancel: () => void;
  onApply: () => void;
}) {
  const size = (html: string) => `${(new TextEncoder().encode(html).length / 1024).toFixed(1)} KB`;
  const unchanged = before === after;
  return (
    <section aria-label="Clean HTML" className="space-y-2 border-t border-slate-200 bg-slate-50 p-3">
      <p className="text-sm font-medium text-slate-800">
        {unchanged
          ? "Nothing to clean: this HTML has no unnecessary tags or attributes."
          : `Clean HTML removes ids, unused classes, empty wrappers and comments. Colours, sizes, links and images stay. ${size(before)} → ${size(after)}`}
      </p>
      {!unchanged ? (
        <div className="grid gap-2 md:grid-cols-2">
          {[
            ["Before", before],
            ["After", after],
          ].map(([label, html]) => (
            <figure key={label} className="space-y-1">
              <figcaption className="text-xs font-medium text-slate-500">{label}</figcaption>
              <iframe
                title={`${label} cleaning`}
                sandbox=""
                srcDoc={cidToPreviewHtml(html, imageUrls)}
                className="h-56 w-full rounded border border-slate-200 bg-white"
              />
            </figure>
          ))}
        </div>
      ) : null}
      <div className="flex justify-end gap-2">
        <button type="button" onClick={onCancel} className="h-8 rounded-md border border-slate-200 bg-white px-3 text-xs font-medium">
          {unchanged ? "Close" : "Cancel"}
        </button>
        {!unchanged ? (
          <button type="button" onClick={onApply} className="h-8 rounded-md bg-slate-900 px-3 text-xs font-medium text-white">
            Apply
          </button>
        ) : null}
      </div>
    </section>
  );
}
