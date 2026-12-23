import { Extension, Mark, Node, type Extensions } from "@tiptap/core";

// Email layout markup for the visual editor (I-98): tables, rows, cells, divs and
// <font>, kept with every attribute they had (width, align, valign, bgcolor,
// style, colspan, cellpadding, ...), so pasted Instantly / Gmail / simple
// one- or two-column layouts survive HTML -> visual -> HTML. The editor is not a
// security boundary: the server sanitizer still decides what is sent.
//
// Cells and divs come in two kinds, because ProseMirror can't mix text and
// blocks in one node: a "text" kind (only inline content, e.g. <td>▸</td>) and a
// "block" kind (paragraphs, nested tables). Text runs inside a block kind are
// wrapped in a bare <div>, which renders exactly like the unwrapped text.

const BLOCK_CHILD =
  "address,article,aside,blockquote,center,dd,details,dir,div,dl,dt,fieldset,figure,footer,form,h1,h2,h3,h4,h5,h6,header,hr,li,main,menu,nav,ol,p,pre,section,table,ul";

function htmlAttrsOf(element: HTMLElement): Record<string, string> {
  return Object.fromEntries(Array.from(element.attributes, (attr) => [attr.name, attr.value]));
}

// ProseMirror writes a "style" attribute through the CSSOM, which turns #222 into
// rgb(34, 34, 34) and drops what the browser doesn't know (mso-*). "STYLE" is
// set with setAttribute instead (HTML lowercases it), so the text is kept as is.
export function rawStyle(attrs: Record<string, string>): Record<string, string> {
  if (!("style" in attrs)) return attrs;
  // Same attribute order as written.
  return Object.fromEntries(
    Object.entries(attrs).map(([name, value]) => [name === "style" ? "STYLE" : name, value]),
  );
}

function hasBlockChild(element: HTMLElement): boolean {
  return Array.from(element.children).some((child) => child.matches(BLOCK_CHILD));
}

const htmlAttrs = {
  htmlAttrs: {
    default: {},
    parseHTML: htmlAttrsOf,
    renderHTML: (attributes: Record<string, unknown>) =>
      rawStyle(attributes.htmlAttrs as Record<string, string>),
  },
};

// Inline runs in a block cell/div are wrapped in this, not in a <p> (margins).
const BLOCK_CONTENT = "(emailDivText | block)+";

const EmailDivText = Node.create({
  name: "emailDivText",
  group: "block",
  content: "inline*",
  priority: 60,
  addAttributes: () => htmlAttrs,
  parseHTML: () => [{ tag: "div", getAttrs: (el) => (hasBlockChild(el) ? false : null) }],
  renderHTML: ({ HTMLAttributes }) => ["div", HTMLAttributes, 0],
});

const EmailDiv = Node.create({
  name: "emailDiv",
  group: "block",
  content: BLOCK_CONTENT,
  priority: 50,
  addAttributes: () => htmlAttrs,
  parseHTML: () => [{ tag: "div" }],
  renderHTML: ({ HTMLAttributes }) => ["div", HTMLAttributes, 0],
});

const cellTag = {
  tag: {
    default: "td",
    parseHTML: (el: HTMLElement) => el.tagName.toLowerCase(),
    rendered: false,
  },
};

const EmailCellText = Node.create({
  name: "emailCellText",
  content: "inline*",
  isolating: true,
  priority: 60,
  addAttributes: () => ({ ...htmlAttrs, ...cellTag }),
  parseHTML: () =>
    ["td", "th"].map((tag) => ({
      tag,
      getAttrs: (el: HTMLElement) => (hasBlockChild(el) ? false : null),
    })),
  renderHTML: ({ node, HTMLAttributes }) => [node.attrs.tag as string, HTMLAttributes, 0],
  // A new line inside a cell, never a new cell.
  addKeyboardShortcuts() {
    return {
      Enter: () =>
        this.editor.state.selection.$from.parent.type.name === this.name &&
        this.editor.commands.setHardBreak(),
    };
  },
});

const EmailCell = Node.create({
  name: "emailCell",
  content: BLOCK_CONTENT,
  isolating: true,
  priority: 50,
  addAttributes: () => ({ ...htmlAttrs, ...cellTag }),
  parseHTML: () => [{ tag: "td" }, { tag: "th" }],
  renderHTML: ({ node, HTMLAttributes }) => [node.attrs.tag as string, HTMLAttributes, 0],
});

const EmailTableRow = Node.create({
  name: "emailTableRow",
  content: "(emailCellText | emailCell)+",
  addAttributes: () => htmlAttrs,
  parseHTML: () => [{ tag: "tr" }],
  renderHTML: ({ HTMLAttributes }) => ["tr", HTMLAttributes, 0],
});

// <thead>/<tbody>/<tfoot>. The HTML parser always adds a <tbody> to rows written
// straight into a <table>, so every table gets one (renders the same).
const EmailTableSection = Node.create({
  name: "emailTableSection",
  content: "emailTableRow+",
  addAttributes: () => ({
    ...htmlAttrs,
    tag: { default: "tbody", parseHTML: (el: HTMLElement) => el.tagName.toLowerCase(), rendered: false },
  }),
  parseHTML: () => [{ tag: "thead" }, { tag: "tbody" }, { tag: "tfoot" }],
  renderHTML: ({ node, HTMLAttributes }) => [node.attrs.tag as string, HTMLAttributes, 0],
});

const EmailTable = Node.create({
  name: "emailTable",
  group: "block",
  content: "emailTableSection+",
  isolating: true,
  addAttributes: () => htmlAttrs,
  parseHTML: () => [{ tag: "table" }],
  renderHTML: ({ HTMLAttributes }) => ["table", HTMLAttributes, 0],
});

// <font color size face> (Gmail signatures).
const EmailFont = Mark.create({
  name: "emailFont",
  // Outside <b>/<i> like Gmail writes it (marks of higher priority nest outside).
  priority: 102,
  addAttributes: () => htmlAttrs,
  parseHTML: () => [{ tag: "font" }],
  renderHTML: ({ HTMLAttributes }) => ["font", HTMLAttributes, 0],
});

// Links and divider lines keep their inline style (colour, text-decoration,
// border). Paragraph styles are not kept: text-align owns that attribute.
const RawStyle = Extension.create({
  name: "emailRawStyle",
  addGlobalAttributes: () => [
    {
      types: ["link", "horizontalRule"],
      attributes: {
        style: {
          default: null,
          parseHTML: (el) => el.getAttribute("style"),
          renderHTML: (attrs) => (attrs.style ? { STYLE: attrs.style as string } : {}),
        },
      },
    },
  ],
});

export const EMAIL_LAYOUT_EXTENSIONS: Extensions = [
  EmailDivText,
  EmailDiv,
  EmailCellText,
  EmailCell,
  EmailTableRow,
  EmailTableSection,
  EmailTable,
  EmailFont,
  RawStyle,
];

// An empty div line has no height in mail clients (the editor shows it as a
// blank line): give it the <br> Gmail uses. Paragraphs get theirs at render
// time (I-83).
export function fillEmptyDivs(html: string): string {
  return html.includes("></div>") ? html.replace(/<div((?:\s[^<>]*)?)><\/div>/g, "<div$1><br></div>") : html;
}
