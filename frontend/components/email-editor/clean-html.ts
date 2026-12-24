// I-100 / ADR-0029 decision 5: "Clean HTML" and the I-99 block-image rule for
// bodies saved from the document editor.
import { NON_TEXT_MARKUP, serializeBody, splitEmailDocument } from "@/components/email-editor/html-document";

// --- I-99 block images ----------------------------------------------------------

// Port of app.modules.templates.rendering.style_block_images (same cases are
// tested on both sides). A VISUAL step gets these styles at render time; the
// document editor saves steps as HTML, so the first such save writes them into
// the body and the email keeps sending as before.
const IMG_TAG = /<img\b[^"'<>]*(?:(?:"[^"]*"|'[^']*')[^"'<>]*)*>/gi;
const IMG_WIDTH = /\swidth="\s*(\d+)\s*(?:px)?\s*"/i;
const IMG_STYLE = /\sstyle="([^"]*)"/i;
const CSS_WIDTH = /(?:^|;)\s*width\s*:\s*(\d+(?:\.\d+)?)px/i;
const BLOCK_IMAGE_MIN_WIDTH = 200;
const BLOCK_IMAGE_STYLE: [string, string][] = [
  ["display", "block"],
  ["max-width", "100%"],
  ["height", "auto"],
  ["border", "0"],
];

function styleBlockImage(tag: string): string {
  const styleMatch = IMG_STYLE.exec(tag);
  const style = styleMatch ? styleMatch[1] : "";
  for (const found of [IMG_WIDTH.exec(tag), CSS_WIDTH.exec(style)]) {
    if (found && Number(found[1]) < BLOCK_IMAGE_MIN_WIDTH) return tag; // an icon
  }
  const present = new Set(
    style
      .split(";")
      .filter((part) => part.includes(":"))
      .map((part) => part.split(":")[0].trim().toLowerCase()),
  );
  const added = BLOCK_IMAGE_STYLE.filter(([name]) => !present.has(name))
    .map(([name, value]) => `${name}:${value}`)
    .join(";");
  if (!added) return tag;
  if (styleMatch) {
    const start = styleMatch.index + styleMatch[0].indexOf('"') + 1;
    const merged = style.trim() ? `${style.trimEnd().replace(/;+$/, "")};${added}` : added;
    return tag.slice(0, start) + merged + tag.slice(start + style.length);
  }
  const closer = tag.endsWith("/>") ? " />" : ">";
  const head = tag.endsWith(closer) ? tag.slice(0, -closer.length) : tag.slice(0, -1);
  return `${head} style="${added}"${closer}`;
}

export function styleBlockImages(html: string): string {
  if (!/<img/i.test(html)) return html;
  return html.replace(IMG_TAG, styleBlockImage);
}

// _EMPTY_PARAGRAPH_RE in backend rendering.py (I-83): an empty <p> gets a <br>.
const EMPTY_PARAGRAPH = /(<p(?:\s[^<>]*)?>)[ \t\r\n]*(<\/p>)/gi;

// A VISUAL step's body as it is saved once it becomes an HTML step (I-100):
// everything VISUAL bodies got at send time is written in, so the email sent
// does not change. Only style_block_images is VISUAL-only; the blank-line <br>
// is added for every mode at send time, written in here so the stored body is
// what is sent.
export function visualBodyAsHtml(html: string): string {
  return styleBlockImages(html).replace(EMPTY_PARAGRAPH, "$1<br>$2");
}

// Leading and trailing blank lines go when an edited body is saved (I-103).
// Works on the source, so everything between them keeps its bytes. Only at the
// top level of the body; what a reader could see (a styled bar) is kept.
const BLANK_TEXT = /^(?:\s|&nbsp;|&#160;|&#xa0;)*$/i;
const BLANK_TAGS = /^(?:p|div|span|font|b|strong|i|em|u|o:p)$/;
const DRAWS = /[\s;"'](?:min-)?height\s*:|background|border|padding/i;

export function trimBlankEdges(html: string): string {
  const { prefix, inner, suffix } = splitEmailDocument(html);
  const classMayDraw = /<style\b/i.test(html);
  const tokens: { start: number; end: number }[] = [];
  let at = 0;
  for (const match of inner.matchAll(NON_TEXT_MARKUP)) {
    if (match.index > at) tokens.push({ start: at, end: match.index });
    at = match.index + match[0].length;
    tokens.push({ start: match.index, end: at });
  }
  if (at < inner.length) tokens.push({ start: at, end: inner.length });

  // The last token of the blank run at one edge (null: none), or "all".
  const blankRun = (list: typeof tokens, backwards: boolean) => {
    const open: string[] = [];
    let edge: { start: number; end: number } | null = null;
    for (const token of list) {
      const source = inner.slice(token.start, token.end);
      if (BLANK_TEXT.test(source)) continue;
      const [, slash, tag] = /^<(\/?)([a-z][^\s/>]*)/i.exec(source) ?? [];
      const name = tag?.toLowerCase() ?? "";
      if (name !== "br") {
        if (!BLANK_TAGS.test(name)) return edge;
        if (!slash && (DRAWS.test(source) || (classMayDraw && /\s(?:class|id)=/i.test(source)))) return edge;
        if ((slash === "/") === backwards) {
          open.push(name);
          continue;
        }
        if (open.pop() !== name) return edge;
      }
      if (open.length === 0 && /^(?:p|div|br)$/.test(name)) edge = token;
    }
    return "all" as const;
  };

  const lead = blankRun(tokens, false);
  if (lead === "all") return html; // nothing but blank lines: not ours to judge
  const trail = blankRun(tokens.reverse(), true);
  if (trail === "all") return html;
  return prefix + inner.slice(lead?.end ?? 0, trail?.start ?? inner.length) + suffix;
}

// --- Clean HTML -------------------------------------------------------------------

const UNWRAP_WHEN_BARE = new Set(["SPAN", "FONT"]);
const EMPTY_REMOVABLE = new Set(["SPAN", "FONT", "B", "STRONG", "I", "EM", "U", "S", "STRIKE", "SMALL", "BIG"]);
const BLOCKS = new Set(["DIV", "P", "TABLE", "UL", "OL", "BLOCKQUOTE", "H1", "H2", "H3", "H4", "H5", "H6", "PRE"]);
// Conditional comments carry Outlook layout (buttons, ghost tables).
const CONDITIONAL = /^\s*(\[if\b|<!\[endif\]|\[endif\])/i;

function unwrap(el: Element) {
  el.replaceWith(...Array.from(el.childNodes));
}

function onlyChildBlock(el: Element): boolean {
  const kids = Array.from(el.childNodes).filter(
    (node) => !(node.nodeType === 3 && !(node.textContent ?? "").trim()),
  );
  return kids.length === 1 && kids[0].nodeType === 1 && BLOCKS.has((kids[0] as Element).tagName);
}

// A Gmail-like tidy-up: what mail clients don't need goes, what readers see
// stays. Removes ids, classes (kept when a <style> block may use them),
// data-* (not Outly's), dir="ltr", ordinary comments, Word's <o:p>, empty
// inline elements and attribute-less <span>/<font>/<div> wrappers. The
// document wrapper (<head>, <style>, <body …>) is kept as it is.
export function cleanEmailHtml(html: string): string {
  const { prefix, inner, suffix } = splitEmailDocument(html);
  const keepClasses = /<style\b/i.test(html);
  const doc = new DOMParser().parseFromString(`<!DOCTYPE html><html><body>${inner}</body></html>`, "text/html");
  const body = doc.body;

  const comments: Comment[] = [];
  const walker = doc.createTreeWalker(body, NodeFilter.SHOW_COMMENT);
  for (let node = walker.nextNode(); node; node = walker.nextNode()) comments.push(node as Comment);
  for (const comment of comments) if (!CONDITIONAL.test(comment.data)) comment.remove();

  // Children before parents, so a wrapper is judged after its content is clean.
  for (const el of Array.from(body.querySelectorAll("*")).reverse()) {
    if (el.tagName === "O:P") {
      unwrap(el);
      continue;
    }
    el.removeAttribute("id");
    if (!keepClasses) el.removeAttribute("class");
    if ((el.getAttribute("dir") ?? "").toLowerCase() === "ltr") el.removeAttribute("dir");
    // An Outly button keeps its options in data-bg, data-color, … (I-99).
    for (const attr of el.hasAttribute("data-outly-button") ? [] : Array.from(el.attributes)) {
      if (attr.name.startsWith("data-") && !attr.name.startsWith("data-outly-")) el.removeAttribute(attr.name);
    }
    if (el.attributes.length > 0) continue;
    if (EMPTY_REMOVABLE.has(el.tagName) && !el.textContent && !el.querySelector("img, br, table")) {
      el.remove();
    } else if (UNWRAP_WHEN_BARE.has(el.tagName) || (el.tagName === "DIV" && onlyChildBlock(el))) {
      unwrap(el);
    }
  }
  return prefix + serializeBody(body) + suffix;
}
