import { Editor, type Extensions } from "@tiptap/core";
import { EmailImage } from "@/components/email-editor/email-image";
import {
  EMAIL_LAYOUT_EXTENSIONS,
  fillEmptyDivs,
} from "@/components/email-editor/email-layout-nodes";
import { Color, FontFamily, FontSize, TextStyle } from "@tiptap/extension-text-style";
import Placeholder from "@tiptap/extension-placeholder";
import TextAlign from "@tiptap/extension-text-align";
import StarterKit from "@tiptap/starter-kit";

// Fonts that render predictably across mail clients. Kept in step with the
// backend sanitizer's font-family allow-list (letters, digits, spaces, commas).
export const EMAIL_FONTS = [
  { label: "Default", value: "" },
  { label: "Arial", value: "Arial, Helvetica, sans-serif" },
  { label: "Georgia", value: "Georgia, serif" },
  { label: "Times New Roman", value: "Times New Roman, Times, serif" },
  { label: "Verdana", value: "Verdana, Geneva, sans-serif" },
  { label: "Trebuchet MS", value: "Trebuchet MS, sans-serif" },
  { label: "Courier New", value: "Courier New, monospace" },
] as const;

export const EMAIL_FONT_SIZES = ["10", "11", "12", "13", "14", "16", "18", "20", "24", "28", "32"];

export function buildEmailExtensions(placeholder?: string): Extensions {
  return [
    StarterKit.configure({
      heading: { levels: [1, 2, 3] },
      // The backend allow-list only keeps href, so target/rel would be stripped
      // on save anyway; keep the editor's output honest.
      link: { openOnClick: false, autolink: false, HTMLAttributes: { target: null, rel: null } },
      trailingNode: false,
    }),
    TextStyle,
    Color,
    FontFamily,
    FontSize,
    TextAlign.configure({ types: ["heading", "paragraph"] }),
    EmailImage,
    ...EMAIL_LAYOUT_EXTENSIONS,
    ...(placeholder ? [Placeholder.configure({ placeholder })] : []),
  ];
}

// --- inline images (cid: <-> displayable URL) -----------------------------

// A 1x1 transparent GIF: keeps the image node in the document (and in the
// saved HTML) while the real display URL is still loading.
const IMAGE_PLACEHOLDER =
  "data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7";

const CID_IMG = /<img\b[^>]*\bsrc=(["'])cid:([A-Za-z0-9_.@-]+)\1[^>]*>/gi;
const DATA_CID_IMG = /<img\b[^>]*\bdata-cid=(["'])([A-Za-z0-9_.@-]+)\1[^>]*>/gi;
const SRC_CID_ATTR = /\bsrc=(["'])cid:[^"']*\1/i;
const SRC_ATTR = /\bsrc=(["'])[^"']*\1/i;
const DATA_CID_ATTR = /\s*\bdata-cid=(["'])[^"']*\1/i;
const CID_SRC_ANYWHERE = /\bsrc=(["'])cid:([A-Za-z0-9_.@-]+)\1/gi;

// Stored HTML -> what the editor can display. Only <img> tags that use cid: are
// touched, so every other byte of the HTML is left exactly as it was.
export function cidToEditorHtml(html: string, urls: Record<string, string>): string {
  if (!html.includes("cid:")) return html;
  return html.replace(CID_IMG, (tag: string, _quote: string, id: string) =>
    tag.replace(SRC_CID_ATTR, () => `src="${urls[id] ?? IMAGE_PLACEHOLDER}" data-cid="${id}"`),
  );
}

// Editor HTML -> stored HTML: the display URL goes back to cid:<id>, and empty
// div lines get their <br>.
export function editorHtmlToCid(editorHtml: string): string {
  const html = fillEmptyDivs(editorHtml);
  if (!html.includes("data-cid")) return html;
  return html.replace(DATA_CID_IMG, (tag: string, _quote: string, id: string) =>
    tag.replace(DATA_CID_ATTR, "").replace(SRC_ATTR, () => `src="cid:${id}"`),
  );
}

// Preview HTML (server-rendered, still cid:) -> displayable, for the iframe.
export function cidToPreviewHtml(html: string, urls: Record<string, string>): string {
  if (!html.includes("cid:")) return html;
  return html.replace(CID_SRC_ANYWHERE, (match: string, _quote: string, id: string) =>
    urls[id] ? `src="${urls[id]}"` : match,
  );
}

export function extractCids(html: string): string[] {
  return Array.from(html.matchAll(CID_SRC_ANYWHERE), (m) => m[2]);
}

// Drop every <img> that references the given content id (used when its file is
// removed, so the body never points at a file that no longer exists).
export function removeCidImages(html: string, contentId: string): string {
  return html.replace(CID_IMG, (tag: string, _quote: string, id: string) =>
    id === contentId ? "" : tag,
  );
}

// --- link validation -------------------------------------------------------

// Mirrors the server allow-list (http, https, mailto). A bare domain gets
// https:// so "example.com" works; anything else (javascript:, data:, {{var}} in
// the scheme position) is rejected.
export function normalizeLinkUrl(raw: string): string | null {
  const value = raw.trim();
  if (!value) return null;
  if (/^(https?:\/\/|mailto:)\S+$/i.test(value)) return value;
  if (/^[^\s:{}/]+\.[a-z]{2,}(?:[/?#]\S*)?$/i.test(value)) return `https://${value}`;
  return null;
}

// --- cursor insertion into plain inputs -----------------------------------

export function insertAtCursor(
  value: string,
  selectionStart: number | null,
  selectionEnd: number | null,
  insert: string,
): { value: string; caret: number } {
  const start = selectionStart ?? value.length;
  const end = selectionEnd ?? start;
  return {
    value: value.slice(0, start) + insert + value.slice(end),
    caret: start + insert.length,
  };
}

// --- round-trip check ------------------------------------------------------

const BLOCK_TAGS = new Set([
  "p", "div", "ul", "ol", "li", "blockquote", "h1", "h2", "h3", "hr", "pre",
  "table", "thead", "tbody", "tr", "td", "th",
]);
const TAG_ALIASES: Record<string, string> = { b: "strong", i: "em", strike: "s", del: "s" };
const IGNORED_ATTRS = new Set(["target", "rel", "class"]);

function escapeText(text: string) {
  return text.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}

function canonicalStyle(style: string) {
  return style
    .split(";")
    .map((part) => part.trim())
    .filter(Boolean)
    .map((part) => {
      const [prop, ...rest] = part.split(":");
      return `${prop.trim().toLowerCase()}:${rest.join(":").trim().replace(/\s+/g, " ").toLowerCase()}`;
    })
    .sort()
    .join(";");
}

const isBlockNode = (n?: Node) =>
  n !== undefined && n.nodeType === 1 && BLOCK_TAGS.has((n as Element).tagName.toLowerCase());

function canonicalChildren(parent: Node): string {
  // Comments count: the visual editor drops them, and Outlook's conditional
  // comments carry layout.
  const kids = Array.from(parent.childNodes).filter((kid) => [1, 3, 8].includes(kid.nodeType));
  const parts = kids.map((kid, index) => {
    if (kid.nodeType === 1) return canonicalElement(kid as Element);
    if (kid.nodeType === 8) return `<!--${kid.textContent ?? ""}-->`;
    let text = (kid.textContent ?? "").replace(/\s+/g, " ");
    // Spaces next to a block edge are not rendered.
    if (index === 0 || isBlockNode(kids[index - 1])) text = text.trimStart();
    if (index === kids.length - 1 || isBlockNode(kids[index + 1])) text = text.trimEnd();
    return escapeText(text);
  });
  if (!kids.some((kid) => isBlockNode(kid))) return parts.join("");
  // Text beside blocks renders as an anonymous block, i.e. like a bare <div>.
  let out = "";
  let run = "";
  kids.forEach((kid, index) => {
    if (isBlockNode(kid)) {
      if (run) out += `<div>${run}</div>`;
      run = "";
      out += parts[index];
    } else {
      run += parts[index];
    }
  });
  return run ? `${out}<div>${run}</div>` : out;
}

function canonicalElement(el: Element): string {
  const rawTag = el.tagName.toLowerCase();
  const tag = TAG_ALIASES[rawTag] ?? rawTag;
  const attrs = Array.from(el.attributes)
    .filter((attr) => !IGNORED_ATTRS.has(attr.name) && attr.value !== "")
    .map((attr) =>
      attr.name === "style"
        ? `style="${canonicalStyle(attr.value)}"`
        : `${attr.name}="${attr.value}"`,
    )
    .filter((attr) => attr !== 'style=""')
    .sort()
    .join(" ");
  const open = attrs ? `<${tag} ${attrs}>` : `<${tag}>`;
  if (["br", "hr", "img"].includes(tag)) return open;

  // The editor wraps list-item text in <p>; hand-written HTML doesn't.
  let inner: Node = el;
  if (tag === "li" && el.children.length === 1 && el.children[0].tagName === "P") {
    const only = el.children[0];
    if (only.attributes.length === 0 && el.childNodes.length === 1) inner = only;
  }
  return `${open}${canonicalChildren(inner)}</${tag}>`;
}

export function canonicalizeHtml(html: string): string {
  const doc = new DOMParser().parseFromString(`<body>${html}</body>`, "text/html");
  return canonicalChildren(doc.body).trim();
}

// Normalized editor output for `html`, or null if the editor can't be created.
export function normalizeThroughEditor(html: string): string | null {
  try {
    const editor = new Editor({ extensions: buildEmailExtensions(), content: html });
    const out = fillEmptyDivs(editor.getHTML());
    editor.destroy();
    return out;
  } catch {
    return null;
  }
}

// True when the visual editor would reproduce `html` without dropping anything.
// Used to decide whether stored (possibly hand-written or legacy) HTML is safe
// to open in the visual editor or must be edited as source.
export function roundTripsCleanly(html: string): boolean {
  if (!html.trim()) return true;
  const out = normalizeThroughEditor(html);
  if (out === null) return false;
  return canonicalizeHtml(out) === canonicalizeHtml(html);
}

// What switching `html` to the visual editor would lose, or null when it
// round-trips (the switch is then silent). I-98: a lossy switch is not offered.
export function visualSwitchLoss(html: string): string[] | null {
  if (!html.trim()) return null;
  const out = normalizeThroughEditor(html);
  if (out !== null && canonicalizeHtml(out) === canonicalizeHtml(html)) return null;
  const lost = describeVisualLoss(html, out ?? "");
  return lost.length ? lost : ["some formatting (spacing, fonts or attributes)"];
}

// --- text blocks of HTML source (the "Edit text" panel, I-98) ----------------

export type TextBlock = { start: number; end: number; text: string };

// Markup a text block never includes: comments (also Outlook conditional ones),
// <![if]>, <!DOCTYPE>, elements whose text is not shown, and tags (quoted
// attribute values may contain ">").
const NON_TEXT =
  /<!--[\s\S]*?-->|<!\[[\s\S]*?\]>|<![^>]*>|<(head|style|script|title|textarea|noscript)\b[\s\S]*?<\/\1\s*>|<\/?[a-zA-Z][^"'<>]*(?:(?:"[^"]*"|'[^']*')[^"'<>]*)*>/gi;

function decodeEntities(raw: string): string {
  if (!raw.includes("&")) return raw;
  const el = document.createElement("textarea");
  el.innerHTML = raw;
  return el.value;
}

// The visible text runs of `html` with their source offsets, so one can be
// replaced without re-serialising (and so changing) the rest of the HTML.
export function listTextBlocks(html: string): TextBlock[] {
  const blocks: TextBlock[] = [];
  const add = (from: number, to: number) => {
    const raw = html.slice(from, to);
    const lead = raw.length - raw.trimStart().length;
    const trail = raw.length - raw.trimEnd().length;
    const text = decodeEntities(raw.slice(lead, raw.length - trail));
    if (text.trim()) blocks.push({ start: from + lead, end: to - trail, text });
  };
  let last = 0;
  for (const match of html.matchAll(NON_TEXT)) {
    add(last, match.index);
    last = match.index + match[0].length;
  }
  add(last, html.length);
  return blocks;
}

export function encodeBlockText(text: string): string {
  return text
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/\u00a0/g, "&nbsp;");
}

export function replaceTextBlock(html: string, block: TextBlock, text: string): string {
  return html.slice(0, block.start) + encodeBlockText(text) + html.slice(block.end);
}

// --- lossless HTML (ADR-0025) ----------------------------------------------

export const ADVANCED_LAYOUT_NOTE =
  "This email uses advanced layout, so it’s kept in HTML mode to preserve it exactly.";

const STYLE_BLOCK = /<style\b[^>]*>[\s\S]*?<\/style\s*>/gi;

// Normalized tag name (case, spaces, underscores, dashes ignored) -> our variable.
const MERGE_FIELDS: Record<string, string> = {
  firstname: "first_name",
  fname: "first_name", // Mailchimp *|FNAME|*
  lastname: "last_name",
  lname: "last_name",
  company: "company",
  companyname: "company",
  email: "email",
  emailaddress: "email",
  phone: "phone",
  phonenumber: "phone",
  website: "website",
};

function mergeField(name: string): string | undefined {
  return MERGE_FIELDS[name.toLowerCase().replace(/[\s_-]/g, "")];
}

function mapTagsInText(text: string): string {
  const simple = (match: string, name: string) => {
    const field = mergeField(name);
    return field ? `{{${field}}}` : match;
  };
  return (
    text
      // {{firstName}}, {{ First Name | there }}: the fallback is kept.
      .replace(
        /\{\{\s*([A-Za-z][A-Za-z _-]*?)\s*(?:\|([^{}]*))?\}\}/g,
        (match: string, name: string, fallback?: string) => {
          const field = mergeField(name);
          if (!field) return match;
          const clean = fallback?.trim();
          return clean ? `{{${field}|${clean}}}` : `{{${field}}}`;
        },
      )
      .replace(/(?<!\{)\{\s*([A-Za-z][A-Za-z _-]*?)\s*\}(?!\})/g, simple)
      .replace(/\[\s*([A-Za-z][A-Za-z _-]*?)\s*\]/g, simple)
      .replace(/%([A-Za-z][A-Za-z_]*)%/g, simple)
      .replace(/\*\|\s*([A-Za-z][A-Za-z_]*)\s*\|\*/g, simple)
  );
}

// Merge tags from other tools -> ours, case-insensitive, outside <style>
// (CSS braces are not tags). Unknown tags are left for the server's
// unknown-variable check.
export function mapMergeTags(html: string): string {
  let out = "";
  let last = 0;
  for (const block of html.matchAll(STYLE_BLOCK)) {
    out += mapTagsInText(html.slice(last, block.index)) + block[0];
    last = (block.index ?? 0) + block[0].length;
  }
  return out + mapTagsInText(html.slice(last));
}

const LOSS_LABELS: Record<string, [string, string]> = {
  table: ["table", "tables"],
  cell: ["table cell", "table cells"],
  style: ["<style> block", "<style> blocks"],
  block: ["styled block (div)", "styled blocks (div)"],
  center: ["centered block", "centered blocks"],
  font: ["<font> tag", "<font> tags"],
  image: ["image", "images"],
  class: ["class attribute", "class attributes"],
  width: ["width", "widths"],
  height: ["height", "heights"],
  background: ["background colour", "background colours"],
  conditional: ["Outlook conditional comment", "Outlook conditional comments"],
};

function layoutFeatures(html: string): Record<string, number> {
  const counts: Record<string, number> = {};
  const add = (key: string) => (counts[key] = (counts[key] ?? 0) + 1);
  const doc = new DOMParser().parseFromString(html, "text/html");
  for (const el of Array.from(doc.querySelectorAll("*"))) {
    const tag = el.tagName.toLowerCase();
    if (tag === "table") add("table");
    else if (tag === "td" || tag === "th") add("cell");
    else if (tag === "style") add("style");
    else if (tag === "center") add("center");
    else if (tag === "font") add("font");
    else if (tag === "img") add("image");
    // A bare <div> (Gmail's dir="ltr" wrapper) reads the same as a paragraph.
    else if (tag === "div" && Array.from(el.attributes).some((a) => a.name !== "dir")) {
      add("block");
    }
    const style = (el.getAttribute("style") ?? "").toLowerCase();
    if (el.hasAttribute("class")) add("class");
    if (el.hasAttribute("width") || /(^|;)\s*(max-)?width\s*:/.test(style)) add("width");
    if (el.hasAttribute("height") || /(^|;)\s*height\s*:/.test(style)) add("height");
    if (el.hasAttribute("bgcolor") || el.hasAttribute("background") || /(^|;)\s*background/.test(style)) {
      add("background");
    }
  }
  const walker = doc.createTreeWalker(doc, NodeFilter.SHOW_COMMENT);
  while (walker.nextNode()) {
    if (/^\s*(\[if\b|<?!?\[endif\])/i.test(walker.currentNode.textContent ?? "")) add("conditional");
  }
  return counts;
}

// What `normalized` (the visual editor's version of `original`) no longer has,
// e.g. ["3 tables", "12 table cells", "1 <style> block"]. Spacing, fonts and
// other clipboard trivia are not listed.
export function describeVisualLoss(original: string, normalized: string): string[] {
  const before = layoutFeatures(original);
  const after = layoutFeatures(normalized);
  return Object.keys(LOSS_LABELS).flatMap((key) => {
    const lost = (before[key] ?? 0) - (after[key] ?? 0);
    if (lost <= 0) return [];
    const [one, many] = LOSS_LABELS[key];
    return [`${lost} ${lost === 1 ? one : many}`];
  });
}

// Pasted clipboard HTML: merge tags mapped, and whether the visual editor would
// lose its layout (then it is kept as HTML instead of being simplified).
export function analyzePastedHtml(html: string): { html: string; advanced: boolean } {
  // Browsers wrap copied HTML in <html><body><!--StartFragment-->…; only the
  // fragment is the content.
  const fragment =
    /<!--StartFragment-->([\s\S]*?)<!--EndFragment-->/.exec(html)?.[1] ??
    html.replace(/^\s*<meta charset=[^>]*>/i, "");
  const mapped = mapMergeTags(fragment);
  const normalized = normalizeThroughEditor(mapped);
  return {
    html: mapped,
    advanced: normalized === null || describeVisualLoss(mapped, normalized).length > 0,
  };
}

// --- variables typed as text -----------------------------------------------

const TEXT_VARIABLES: Record<string, string> = {
  "first name": "{{first_name}}",
  "last name": "{{last_name}}",
  "company name": "{{company}}",
};
const LABEL = "(First Name|Last Name|Company Name)";
const GREETING_TEXT_VARIABLE = new RegExp(
  `\\b(Hi|Hello|Hey|Dear|Good (?:morning|afternoon|evening))([ \\t]*,?[ \\t]+)${LABEL}\\b`,
  "gi",
);
const BRACKETED_TEXT_VARIABLE = new RegExp(
  `(?:\\[|\\(|\\{|&lt;)[ \\t]*${LABEL}[ \\t]*(?:\\]|\\)|\\}|&gt;)`,
  "gi",
);

// Plain text such as "Dear First Name ," (an Instantly variable chip pasted as
// its label) where a variable was meant. Returns the labels found.
export function findTextVariables(html: string): string[] {
  const found = new Set<string>();
  for (const re of [GREETING_TEXT_VARIABLE, BRACKETED_TEXT_VARIABLE]) {
    for (const match of html.matchAll(re)) found.add(match[match.length - 1].toLowerCase());
  }
  return Array.from(found).map((label) => label.replace(/\b\w/g, (c) => c.toUpperCase()));
}

export function replaceTextVariables(html: string): string {
  return html
    .replace(
      GREETING_TEXT_VARIABLE,
      (_m: string, greeting: string, gap: string, label: string) =>
        `${greeting}${gap}${TEXT_VARIABLES[label.toLowerCase()]}`,
    )
    .replace(
      BRACKETED_TEXT_VARIABLE,
      (_m: string, label: string) => TEXT_VARIABLES[label.toLowerCase()],
    );
}

// --- images that stop loading -----------------------------------------------

const EXPIRING_IMAGE_HOST =
  /^(?:lh\d*\.googleusercontent\.com|photos\.google\.com|photos\.app\.goo\.gl|drive\.google\.com|drive\.usercontent\.google\.com|docs\.google\.com)$/i;
const IMG_SRC = /<img\b[^>]*?\bsrc=(["'])(.*?)\1/gi;

// External image sources (as written in the HTML) on hosts that expire their
// links or block hot-linking.
export function findExpiringImages(html: string): string[] {
  const found = new Set<string>();
  for (const match of html.matchAll(IMG_SRC)) {
    try {
      if (EXPIRING_IMAGE_HOST.test(new URL(match[2].replace(/&amp;/g, "&")).hostname)) {
        found.add(match[2]);
      }
    } catch {
      // Not an absolute URL (cid:, relative): nothing to warn about.
    }
  }
  return Array.from(found);
}

export function replaceImageSrc(html: string, oldSrc: string, newSrc: string): string {
  return html.replace(IMG_SRC, (tag: string, quote: string, src: string) =>
    src === oldSrc ? tag.replace(`${quote}${src}${quote}`, `${quote}${newSrc}${quote}`) : tag,
  );
}
