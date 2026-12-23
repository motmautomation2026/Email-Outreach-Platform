import { Node } from "@tiptap/core";

// "Button" element of the visual editor (I-99): a bulletproof email button.
// Mail clients ignore CSS buttons unevenly, so it is a one-cell table whose
// cell carries the colour (bgcolor + inline style) with the link inside, and
// for Outlook on Windows (Word engine: no padding or border-radius on links) a
// VML rounded rectangle in a conditional comment, with the table hidden from it.
// ProseMirror can't hold comments, so the fallback is added to the editor's
// HTML output by addButtonFallbacks(), the same way on every save.

export type ButtonOptions = {
  text: string;
  href: string;
  bg: string;
  color: string;
  radius: number;
  padding: string;
};

export const BUTTON_SIZES = [
  { label: "Small", value: "8px 16px" },
  { label: "Medium", value: "12px 24px" },
  { label: "Large", value: "16px 32px" },
] as const;
export const BUTTON_CORNERS = [
  { label: "Square", value: 0 },
  { label: "Rounded", value: 6 },
  { label: "Pill", value: 24 },
] as const;
export const BUTTON_DEFAULTS: ButtonOptions = {
  text: "Click here",
  href: "",
  bg: "#2563eb",
  color: "#ffffff",
  radius: 6,
  padding: "12px 24px",
};

const HEX = /^#[0-9a-fA-F]{6}$/;

// Values that are written into style attributes and VML are allow-listed, so
// nothing typed (or hand-edited in HTML mode) can inject CSS or markup.
export function cleanButton(input: Partial<ButtonOptions>): ButtonOptions {
  const radius = Number(input.radius);
  return {
    text: (input.text ?? "").trim() || BUTTON_DEFAULTS.text,
    // < > " ' would break out of the attribute or the Outlook comment.
    href: (input.href ?? "").replace(/[<>"']/g, (c) => encodeURIComponent(c)),
    bg: HEX.test(input.bg ?? "") ? (input.bg as string) : BUTTON_DEFAULTS.bg,
    color: HEX.test(input.color ?? "") ? (input.color as string) : BUTTON_DEFAULTS.color,
    radius: Number.isFinite(radius) ? Math.min(24, Math.max(0, Math.round(radius))) : 6,
    padding: BUTTON_SIZES.some((size) => size.value === input.padding)
      ? (input.padding as string)
      : BUTTON_DEFAULTS.padding,
  };
}

function linkStyle(b: ButtonOptions): string {
  return (
    `display:inline-block;padding:${b.padding};font-family:Arial,Helvetica,sans-serif;` +
    `font-size:16px;font-weight:bold;line-height:20px;color:${b.color};text-decoration:none;` +
    `border-radius:${b.radius}px;background-color:${b.bg};`
  );
}

const fromTable = (name: string) => (el: HTMLElement) => el.getAttribute(`data-${name}`);

export const EmailButton = Node.create({
  name: "emailButton",
  group: "block",
  atom: true,
  selectable: true,
  draggable: true,

  addAttributes() {
    return {
      text: {
        default: BUTTON_DEFAULTS.text,
        parseHTML: (el) => el.querySelector("a")?.textContent ?? "",
        rendered: false,
      },
      href: {
        default: "",
        parseHTML: (el) => el.querySelector("a")?.getAttribute("href") ?? "",
        rendered: false,
      },
      bg: { default: BUTTON_DEFAULTS.bg, parseHTML: fromTable("bg"), rendered: false },
      color: { default: BUTTON_DEFAULTS.color, parseHTML: fromTable("color"), rendered: false },
      radius: { default: BUTTON_DEFAULTS.radius, parseHTML: fromTable("radius"), rendered: false },
      padding: { default: BUTTON_DEFAULTS.padding, parseHTML: fromTable("padding"), rendered: false },
    };
  },

  // Before the generic layout table rule (priority 50).
  parseHTML: () => [{ tag: "table[data-outly-button]", priority: 60 }],

  renderHTML({ node }) {
    const b = cleanButton(node.attrs as Partial<ButtonOptions>);
    return [
      "table",
      {
        role: "presentation",
        cellpadding: "0",
        cellspacing: "0",
        border: "0",
        "data-outly-button": "",
        "data-bg": b.bg,
        "data-color": b.color,
        "data-radius": String(b.radius),
        "data-padding": b.padding,
      },
      [
        "tbody",
        [
          "tr",
          [
            "td",
            { align: "center", bgcolor: b.bg, STYLE: `border-radius:${b.radius}px;` },
            ["a", { href: b.href, STYLE: linkStyle(b) }, b.text],
          ],
        ],
      ],
    ];
  },
});

const BUTTON_TABLE =
  /<table role="presentation" cellpadding="0" cellspacing="0" border="0" data-outly-button="" data-bg="(#[0-9a-fA-F]{6})" data-color="(#[0-9a-fA-F]{6})" data-radius="(\d+)" data-padding="(\d+)px (\d+)px">[\s\S]*?<\/table>/g;
const BUTTON_LINK = /<a href="([^"]*)" style="[^"]*">([\s\S]*?)<\/a>/;

// Editor output -> with the Outlook fallback around every button. Only the
// editor's own button tables match, so hand-written HTML is never touched.
export function addButtonFallbacks(html: string): string {
  if (!html.includes("data-outly-button")) return html;
  return html.replace(
    BUTTON_TABLE,
    (table: string, bg: string, color: string, radius: string, py: string, px: string) => {
      const link = BUTTON_LINK.exec(table);
      if (!link) return table;
      const [, href, text] = link;
      const height = Number(py) * 2 + 20;
      const width = Math.max(100, Math.round(text.length * 9 + Number(px) * 2));
      const arc = Math.min(50, Math.round((Number(radius) / height) * 100));
      const vml =
        `<v:roundrect xmlns:v="urn:schemas-microsoft-com:vml" xmlns:w="urn:schemas-microsoft-com:office:word" ` +
        `href="${href}" style="height:${height}px;v-text-anchor:middle;width:${width}px;" arcsize="${arc}%" ` +
        `stroke="f" fillcolor="${bg}"><w:anchorlock /><center style="color:${color};` +
        `font-family:Arial,Helvetica,sans-serif;font-size:16px;font-weight:bold;">${text}</center></v:roundrect>`;
      return `<!--[if mso]>${vml}<![endif]--><!--[if !mso]><!-->${table}<!--<![endif]-->`;
    },
  );
}

// The finished HTML of one button, as the editor writes it (same serializer).
export function buttonMarkup(options: Partial<ButtonOptions>): string {
  const b = cleanButton(options);
  const table = document.createElement("table");
  for (const [name, value] of Object.entries({
    role: "presentation",
    cellpadding: "0",
    cellspacing: "0",
    border: "0",
    "data-outly-button": "",
    "data-bg": b.bg,
    "data-color": b.color,
    "data-radius": String(b.radius),
    "data-padding": b.padding,
  })) {
    table.setAttribute(name, value);
  }
  const td = table.appendChild(document.createElement("tbody")).appendChild(document.createElement("tr")).appendChild(document.createElement("td"));
  td.setAttribute("align", "center");
  td.setAttribute("bgcolor", b.bg);
  td.setAttribute("style", `border-radius:${b.radius}px;`);
  const a = td.appendChild(document.createElement("a"));
  a.setAttribute("href", b.href);
  a.setAttribute("style", linkStyle(b));
  a.textContent = b.text;
  return addButtonFallbacks(table.outerHTML);
}
