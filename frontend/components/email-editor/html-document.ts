// I-100 / ADR-0029: the email body edited as a document (contenteditable), not
// re-modelled through an editor schema. What is not edited stays byte for byte.
//
// - The document wrapper (<!DOCTYPE>, <html>, <head> with its <style> blocks,
//   <body ...>, and what follows </body>) is never put in the editable area: it
//   is kept as a string and written back unchanged.
// - Opening and saving without edits returns the stored HTML itself (the editor
//   only reports a change after an edit).
// - An edit that only changes text (typing, deleting characters, replacing a
//   word) is written into the original source: only the bytes of the edited
//   text runs change.
// - Any other edit (bold, Enter, an inserted image, a paste) is saved as the
//   browser serializes the edited body. The DOM is the same, but markup the
//   parser normalizes is written in its normal form (an implied <tbody>, <br />
//   as <br>, entities as characters).
//
// No dependency: it runs in the editor's iframe, in jsdom tests and in the
// engine benchmark (ADR-0029).

// Markup that never holds editable text: comments (also Outlook conditional
// ones), <![if]>, <!DOCTYPE>, elements whose text is not shown, and tags
// (quoted attribute values may contain ">").
export const NON_TEXT_MARKUP =
  /<!--[\s\S]*?-->|<!\[[\s\S]*?\]>|<![^>]*>|<(head|style|script|title|textarea|noscript)\b[\s\S]*?<\/\1\s*>|<\/?[a-zA-Z][^"'<>]*(?:(?:"[^"]*"|'[^']*')[^"'<>]*)*>/gi;

const RAW_TEXT_PARENTS = new Set(["STYLE", "SCRIPT", "TITLE", "TEXTAREA", "NOSCRIPT", "HEAD"]);
const BODY_OPEN = /<body\b[^"'<>]*(?:(?:"[^"]*"|'[^']*')[^"'<>]*)*>/i;
const BODY_CLOSE = /<\/body\s*>/gi;

// A 1x1 transparent GIF, shown until an uploaded image's display URL arrives.
const IMAGE_PLACEHOLDER =
  "data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7";
const CID_ATTR = "data-outly-cid";
// Marks the image selected in the editor; never part of the saved HTML.
export const SELECTED_ATTR = "data-outly-selected";

export type SplitDocument = { prefix: string; inner: string; suffix: string };

// "<html><head>…</head><body …>" | inner | "</body></html>". A fragment (no
// <body>) is all inner.
export function splitEmailDocument(html: string): SplitDocument {
  const open = BODY_OPEN.exec(html);
  if (!open) return { prefix: "", inner: html, suffix: "" };
  const start = open.index + open[0].length;
  let close = -1;
  for (const match of html.matchAll(BODY_CLOSE)) if (match.index >= start) close = match.index;
  if (close < 0) return { prefix: html.slice(0, start), inner: html.slice(start), suffix: "" };
  return { prefix: html.slice(0, start), inner: html.slice(start, close), suffix: html.slice(close) };
}

// The one base stylesheet of the editor and the preview (I-103), so spacing is
// the same in both. None for a full email document: it is shown as it is sent.
export function emailBaseCss(html: string): string {
  if (/^\s*(?:<!doctype\b|<html\b)/i.test(html)) return "";
  return `
body{margin:0;padding:16px;font-family:Arial,Helvetica,sans-serif;font-size:14px;line-height:1.5;color:#0f172a;overflow-wrap:break-word}
img{max-width:100%;height:auto}p{margin:0 0 .75em}
`;
}

export type EmailSession = SplitDocument & {
  // Source offsets of each text run of `inner`, in document order, or null when
  // they do not line up 1:1 with the DOM's text nodes (then every edit is saved
  // through the serializer).
  runs: { start: number; end: number }[] | null;
  initialTexts: string[];
  structure: string;
};

function decodeEntities(doc: Document, raw: string): string {
  if (!raw.includes("&")) return raw;
  const el = doc.createElement("textarea");
  el.innerHTML = raw;
  return el.value;
}

function textRuns(doc: Document, inner: string) {
  const runs: { start: number; end: number; text: string }[] = [];
  let last = 0;
  const add = (from: number, to: number) => {
    if (to > from) {
      const text = decodeEntities(doc, inner.slice(from, to)).replace(/\r\n?/g, "\n");
      runs.push({ start: from, end: to, text });
    }
  };
  for (const match of inner.matchAll(NON_TEXT_MARKUP)) {
    add(last, match.index);
    last = match.index + match[0].length;
  }
  add(last, inner.length);
  return runs;
}

// The editable text nodes of `root`, in document order.
export function editableTextNodes(root: Node): Text[] {
  const out: Text[] = [];
  const doc = root.ownerDocument ?? (root as Document);
  const walker = doc.createTreeWalker(root, 4 /* NodeFilter.SHOW_TEXT */);
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    if (!RAW_TEXT_PARENTS.has(node.parentElement?.tagName ?? "")) out.push(node as Text);
  }
  return out;
}

// Everything about the body except the content of its text nodes. Equal before
// and after an edit means only text changed.
export function structureKey(root: Node): string {
  const parts: string[] = [];
  const walk = (node: Node) => {
    for (let child = node.firstChild; child; child = child.nextSibling) {
      if (child.nodeType === 3) {
        parts.push(RAW_TEXT_PARENTS.has(node.nodeName) ? `#${(child as Text).data}` : "#");
      } else if (child.nodeType === 8) {
        parts.push(`<!--${(child as Comment).data}-->`);
      } else if (child.nodeType === 1) {
        const el = child as Element;
        const cid = el.hasAttribute(CID_ATTR);
        parts.push(`<${el.tagName}`);
        for (const attr of Array.from(el.attributes)) {
          if (attr.name === SELECTED_ATTR) continue;
          if (cid && (attr.name === "src" || attr.name === CID_ATTR)) continue;
          parts.push(` ${attr.name}="${attr.value}"`);
        }
        parts.push(">");
        walk(el);
        parts.push(`</${el.tagName}>`);
      }
    }
  };
  walk(root);
  return parts.join("");
}

// Writes the email into `doc` (the editor iframe's document) and returns what
// is needed to save it back. Uploaded images (src="cid:…") are shown with their
// display URL; the stored HTML keeps cid:.
// First thing in the editor's document, so nothing in an email runs: no
// <script>, on* handler or javascript: link, no plugin, frame or form post.
// A second guard behind the frame's sandbox (no allow-scripts). Never saved:
// only the stored prefix and the body are.
export const EDITOR_CSP_META =
  `<meta http-equiv="Content-Security-Policy" content="script-src 'none'; object-src 'none'; frame-src 'none'; form-action 'none'">`;

export function loadEmail(doc: Document, html: string, imageUrls: Record<string, string> = {}): EmailSession {
  const split = splitEmailDocument(html);
  // Standards mode, like the mail clients' web views (no quirks parsing).
  const doctype = /^\s*<!doctype/i.test(split.prefix) ? "" : "<!DOCTYPE html>";
  doc.open();
  // Not the stored suffix: the parser moves whitespace after </body> into the
  // body, which would add to the last text run. The suffix is saved as stored.
  doc.write(
    split.prefix
      ? `${doctype}${split.prefix}${split.inner}</body></html>`.replace(/^(\s*<!doctype[^>]*>)/i, `$1${EDITOR_CSP_META}`)
      : `<!DOCTYPE html><html><head>${EDITOR_CSP_META}</head><body>${split.inner}</body></html>`,
  );
  doc.close();
  showImages(doc, imageUrls);
  const runs = textRuns(doc, split.inner);
  const texts = editableTextNodes(doc.body).map((node) => node.data);
  const aligned = runs.length === texts.length && runs.every((run, i) => run.text === texts[i]);
  return {
    ...split,
    runs: aligned ? runs.map(({ start, end }) => ({ start, end })) : null,
    initialTexts: texts,
    structure: structureKey(doc.body),
  };
}

// Uploaded images: display URL in the editor, cid: in what is saved.
export function showImages(doc: Document, imageUrls: Record<string, string>) {
  for (const img of Array.from(doc.body.querySelectorAll("img"))) {
    const src = img.getAttribute("src") ?? "";
    const cid = img.getAttribute(CID_ATTR) ?? (src.startsWith("cid:") ? src.slice(4) : null);
    if (cid === null) continue;
    img.setAttribute(CID_ATTR, cid);
    img.setAttribute("src", imageUrls[cid] ?? IMAGE_PLACEHOLDER);
  }
}

export function encodeText(text: string): string {
  return text
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/\u00a0/g, "&nbsp;");
}

// <![if !supportLists]> (Word) is a bogus comment to an HTML parser.
const DOWNLEVEL_COMMENT = /<!--\[(if\b[^\]<>]*|endif)\]-->/gi;

// The browser's serialization of an edited body, with the editor-only changes
// undone (on a copy: a regex could miss a tag whose attribute holds ">", and
// would then store a temporary display URL).
export function serializeBody(body: HTMLElement): string {
  const copy = body.cloneNode(true) as HTMLElement;
  for (const img of Array.from(copy.querySelectorAll(`img[${CID_ATTR}]`))) {
    img.setAttribute("src", `cid:${img.getAttribute(CID_ATTR)}`);
    img.removeAttribute(CID_ATTR);
  }
  for (const el of Array.from(copy.querySelectorAll(`[${SELECTED_ATTR}]`))) el.removeAttribute(SELECTED_ATTR);
  return copy.innerHTML.replace(DOWNLEVEL_COMMENT, "<![$1]>");
}

// The HTML to store for the document as it is now.
export function serializeEmail(doc: Document, session: EmailSession): string {
  const body = doc.body;
  if (session.runs && structureKey(body) === session.structure) {
    const nodes = editableTextNodes(body);
    let out = "";
    let last = 0;
    nodes.forEach((node, i) => {
      if (node.data === session.initialTexts[i]) return;
      const run = session.runs![i];
      out += session.inner.slice(last, run.start) + encodeText(node.data);
      last = run.end;
    });
    return session.prefix + out + session.inner.slice(last) + session.suffix;
  }
  return session.prefix + serializeBody(body) + session.suffix;
}
