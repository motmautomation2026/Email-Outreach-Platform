// I-98: HTML -> visual -> HTML keeps typical email layouts (tables, styled divs,
// <font>, styled links); what it can't keep is named and the switch refused.
import { readFileSync } from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

import {
  analyzePastedHtml,
  canonicalizeHtml,
  listTextBlocks,
  mapMergeTags,
  normalizeThroughEditor,
  replaceTextBlock,
  roundTripsCleanly,
  visualSwitchLoss,
} from "@/components/email-editor/email-html";

const DIR = path.resolve(__dirname, "../../../tests/fixtures/email-html");
const fixture = (name: string) => mapMergeTags(readFileSync(path.join(DIR, name), "utf8"));

// Fixture -> survives a visual round-trip? (reported in the I-98 completion note)
const REPORT: [string, boolean][] = [
  ["gmail-signature.html", true],
  ["instantly-paste.html", true],
  ["hand-written.html", false], // <span style="color:#hex"> comes back as rgb()
  ["mailchimp-responsive.html", false], // <style>, media queries, MSO comments, <head>
  ["outlook-word.html", false], // <style>, MSO comments, <o:p>, Word classes
];

describe("fixture round-trips through the visual editor", () => {
  it.each(REPORT)("%s round-trips: %s", (name, survives) => {
    expect(roundTripsCleanly(fixture(name))).toBe(survives);
  });

  it.each(REPORT.filter(([, ok]) => ok))("%s: editor output is stable (fixed point)", (name) => {
    const once = normalizeThroughEditor(fixture(name)) ?? "";
    expect(normalizeThroughEditor(once)).toBe(once);
    expect(canonicalizeHtml(once)).toBe(canonicalizeHtml(fixture(name)));
  });

  it("keeps the Stancor-style ▸ bullet table cell for cell, attributes and styles as written", () => {
    const out = normalizeThroughEditor(fixture("instantly-paste.html")) ?? "";
    expect(out).toContain(
      '<td style="width: 24px; vertical-align: top; color: #c0392b;" valign="top">▸</td>',
    );
    expect(out).toContain('<td style="padding: 0 0 6px 0;">Laser cutting up to 25 mm, shipped in 5 days</td>');
    expect(out).toContain('<table style="border-collapse: collapse; width: 100%;" cellpadding="0" cellspacing="0" border="0">');
    expect(out).toContain('<div style="font-family: Arial, sans-serif; font-size: 14px; color: #222222;">');
    expect(out.match(/<tr>/g)).toHaveLength(3);
  });

  it("keeps the common email attributes on tables, rows and cells", () => {
    const html =
      '<table width="600" align="center" bgcolor="#ffffff" cellpadding="8" cellspacing="0" border="0" role="presentation" style="max-width:600px;mso-table-lspace:0pt">' +
      '<tbody><tr bgcolor="#f0f4f8"><th align="left" valign="top" colspan="2" style="padding:4px 8px;border:1px solid #ddd">Head</th></tr>' +
      '<tr><td width="50%">Left</td><td width="50%" height="40" valign="middle">Right</td></tr></tbody></table>';
    expect(roundTripsCleanly(html)).toBe(true);
    expect(normalizeThroughEditor(html)).toBe(html);
  });

  it("keeps a two-column layout with paragraphs and images inside cells", () => {
    const html =
      '<table width="100%"><tbody><tr><td valign="top"><p>Left text</p><p><img src="https://cdn.example.com/a.png" width="120" height="60" alt="A"></p></td>' +
      '<td valign="top"><p>Right <a href="https://example.com" style="color:#e85d04;text-decoration:none">link</a></p></td></tr></tbody></table>';
    expect(roundTripsCleanly(html)).toBe(true);
  });

  it("keeps a nested table", () => {
    const html =
      '<table><tbody><tr><td><table cellpadding="4"><tbody><tr><td bgcolor="#eee">Inner</td></tr></tbody></table></td></tr></tbody></table>';
    expect(roundTripsCleanly(html)).toBe(true);
  });

  it("adds the <br> mail clients need to an empty div line", () => {
    expect(normalizeThroughEditor('<div style="color:red">A</div><div></div>')).toBe(
      '<div style="color:red">A</div><div><br></div>',
    );
  });

  it.each([
    ["a <style> block", "<style>p{color:red}</style><p>Hi</p>", /<style> block/],
    ["an Outlook conditional comment", "<p>Hi</p><!--[if mso]><table><tr><td><![endif]--><p>x</p>", /Outlook conditional comment/],
    ["a <colgroup>", '<table><colgroup><col width="50"></colgroup><tbody><tr><td>x</td></tr></tbody></table>', /./],
  ])("names what %s would lose", (_label, html, pattern) => {
    const loss = visualSwitchLoss(html);
    expect(loss).not.toBeNull();
    expect(loss?.join(", ")).toMatch(pattern);
  });

  it("allows the switch (no loss) for content that round-trips", () => {
    expect(visualSwitchLoss(fixture("instantly-paste.html"))).toBeNull();
    expect(visualSwitchLoss("")).toBeNull();
  });

  it("names a generic loss when only formatting differs", () => {
    expect(visualSwitchLoss('<p><span style="letter-spacing:2px">Hi</span></p>')).toEqual([
      "some formatting (spacing, fonts or attributes)",
    ]);
  });
});

describe("pasting a layout the editor keeps", () => {
  it("stays in the visual editor (Instantly, Gmail signature)", () => {
    expect(analyzePastedHtml(fixture("instantly-paste.html")).advanced).toBe(false);
    expect(analyzePastedHtml(fixture("gmail-signature.html")).advanced).toBe(false);
  });
});

describe("edit text in HTML mode", () => {
  const html =
    '<!DOCTYPE html><html><head><title>T</title><style>p{color:red}</style></head><body>' +
    '<!--[if mso]><v:rect>Outlook only</v:rect><![endif]-->' +
    '<table><tr><td title="a>b">Fish &amp; chips</td><td>  </td><td>Hi <b>{{first_name}}</b>,</td></tr></table>' +
    "<script>bad()</script></body></html>";

  it("lists only visible text, never tags, comments, <head>, <style> or <script>", () => {
    expect(listTextBlocks(html).map((block) => block.text)).toEqual([
      "Fish & chips",
      "Hi",
      "{{first_name}}",
      ",",
    ]);
  });

  it("replaces one block and leaves every other byte alone", () => {
    const [first] = listTextBlocks(html);
    const next = replaceTextBlock(html, first, "Tea <& cake>");
    expect(next).toBe(html.replace("Fish &amp; chips", "Tea &lt;&amp; cake&gt;"));
  });

  it("keeps the surrounding whitespace of a block", () => {
    const source = "<p>\n  Hello there\n</p>";
    const [block] = listTextBlocks(source);
    expect(block.text).toBe("Hello there");
    expect(replaceTextBlock(source, block, "Bye")).toBe("<p>\n  Bye\n</p>");
  });

  it("decodes and re-encodes non-breaking spaces", () => {
    const source = "<p>A&nbsp;B</p>";
    const [block] = listTextBlocks(source);
    expect(block.text).toBe("A\u00a0B");
    expect(replaceTextBlock(source, block, "A\u00a0C")).toBe("<p>A&nbsp;C</p>");
  });
});
