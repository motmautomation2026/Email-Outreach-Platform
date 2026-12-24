// I-100: Clean HTML (Gmail-like tidy-up) and the I-99 block-image rule used
// when a VISUAL step is first saved from the document editor (ADR-0029).
import { readFileSync } from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

import { cleanEmailHtml, styleBlockImages, trimBlankEdges, visualBodyAsHtml } from "@/components/email-editor/clean-html";

const fixture = (dir: string, name: string) =>
  readFileSync(path.resolve(__dirname, "../../../tests/fixtures", dir, name), "utf8");

const BLOCK = "display:block;max-width:100%;height:auto;border:0";

// Same cases as backend/tests/test_email_images.py::TestStyleBlockImages.
describe("styleBlockImages (parity with style_block_images)", () => {
  it("makes two wide images in one paragraph blocks", () => {
    expect(styleBlockImages('<p><img src="cid:a" width="600"><img src="cid:b" width="600"></p>')).toBe(
      `<p><img src="cid:a" width="600" style="${BLOCK}"><img src="cid:b" width="600" style="${BLOCK}"></p>`,
    );
  });

  it.each(["24", "100", "150", "199"])("keeps a %s px icon inline", (width) => {
    const html = `<p>Call <img src="cid:i" width="${width}"> us</p>`;
    expect(styleBlockImages(html)).toBe(html);
  });

  it("keeps a small CSS width inline", () => {
    const html = '<img src="cid:i" style="width:32px">';
    expect(styleBlockImages(html)).toBe(html);
  });

  it.each(['<img src="cid:a">', '<img src="cid:a" width="100%">', '<img src="cid:a" width="200">'])(
    "styles %s",
    (tag) => expect(styleBlockImages(tag)).toContain(BLOCK),
  );

  it("keeps existing styles and never overrides them", () => {
    expect(
      styleBlockImages('<img src="cid:a" width="480" style="border-radius:8px; display:inline-block">'),
    ).toBe(
      '<img src="cid:a" width="480" style="border-radius:8px; display:inline-block;max-width:100%;height:auto;border:0">',
    );
  });

  it("is idempotent and handles self-closed tags", () => {
    const once = styleBlockImages('<p><img src="cid:a" width="600"></p>');
    expect(styleBlockImages(once)).toBe(once);
    expect(styleBlockImages('<img src="cid:a" />')).toBe(`<img src="cid:a" style="${BLOCK}" />`);
  });

  it("is not fooled by '>' inside an attribute", () => {
    expect(styleBlockImages('<img alt="a > b" width="600">')).toBe(
      `<img alt="a > b" width="600" style="${BLOCK}">`,
    );
  });
});

describe("visualBodyAsHtml (a VISUAL step saved as HTML)", () => {
  // The expected file is made by the backend's own rules; the backend test
  // test_visual_saved_as_html.py proves it sends exactly what VISUAL sent.
  it("writes in the block-image styles and blank-line <br> VISUAL got at send time", () => {
    expect(visualBodyAsHtml(fixture("email-editor/visual-to-html", "visual.html"))).toBe(
      fixture("email-editor/visual-to-html", "saved-as-html.html"),
    );
  });

  it("is already final for its own output", () => {
    const saved = fixture("email-editor/visual-to-html", "saved-as-html.html");
    expect(visualBodyAsHtml(saved)).toBe(saved);
  });
});

describe("cleanEmailHtml", () => {
  it("removes ids, classes, data attributes, dir=ltr, comments and empty wrappers", () => {
    const dirty =
      '<!--StartFragment--><div dir="ltr" id="m_1" class="gmail_default" data-smartmail="x">' +
      '<div><p class="MsoNormal">Hi <span>there</span><span></span><b></b></p></div></div>';
    expect(cleanEmailHtml(dirty)).toBe("<p>Hi there</p>");
  });

  it("keeps colours, sizes, fonts, links, images, tables and conditional comments", () => {
    const html =
      '<p style="color:#c00;font-size:18px"><font face="Georgia" color="#333">Hi</font> ' +
      '<a href="https://e.com" style="color:#1a73e8">link</a></p>' +
      '<table cellpadding="0" bgcolor="#eee"><tbody><tr><td width="300">' +
      '<img src="cid:a" width="300" alt="x"></td></tr></tbody></table>' +
      '<!--[if mso]><v:roundrect href="https://e.com">B</v:roundrect><![endif]-->';
    expect(cleanEmailHtml(html)).toBe(html);
  });

  it("keeps Outly's own data attributes (the button)", () => {
    const html = '<table data-outly-button="" data-bg="#2563eb"><tbody><tr><td>x</td></tr></tbody></table>';
    expect(cleanEmailHtml(html)).toBe(html);
  });

  it("keeps classes when a <style> block may use them, and the document wrapper", () => {
    const html = fixture("email-html", "mailchimp-responsive.html");
    const cleaned = cleanEmailHtml(html);
    expect(cleaned.slice(0, cleaned.indexOf("<body"))).toBe(html.slice(0, html.indexOf("<body")));
    expect((cleaned.match(/class="/g) ?? []).length).toBe(
      (html.slice(html.indexOf("<body")).match(/class="/g) ?? []).length,
    );
  });

  it("unwraps Word's <o:p> and keeps its blank line and downlevel conditionals", () => {
    const html = fixture("email-html", "outlook-word.html");
    const cleaned = cleanEmailHtml(html);
    expect(cleaned).not.toContain("<o:p>");
    expect(cleaned).toContain('<p class="MsoNormal">&nbsp;</p>');
    expect(cleaned).toContain("<![if !supportLists]>");
  });

  it("keeps every link, image and colour of the production fixtures", () => {
    for (const name of ["stancor-two-column.html", "alan-scott-banners.html", "gmail-plain-signature.html"]) {
      const html = fixture("email-editor", name);
      const cleaned = cleanEmailHtml(html);
      for (const re of [/<a\b/g, /<img\b/g, /color:/g, /<table\b/g]) {
        expect(cleaned.match(re)?.length ?? 0).toBe(html.match(re)?.length ?? 0);
      }
    }
  });
});

describe("trimBlankEdges (I-103)", () => {
  it.each([
    ["<p></p><p></p><div>Dear {{first_name}} ,</div><div>Hi</div>", "<div>Dear {{first_name}} ,</div><div>Hi</div>"],
    ["<p>A</p><p><br></p>\n<p>&nbsp;</p><br/><div>\u00a0</div>", "<p>A</p>"],
    ['<div dir="ltr"><p style="margin:0;line-height:1.5"><span><br></span></p></div><p>A</p>', "<p>A</p>"],
    ["Hi<br>there<br>", "Hi<br>there"],
    // The document wrapper stays.
    ["<html><body><p></p><p>A</p><p></p></body></html>", "<html><body><p>A</p></body></html>"],
  ])("trims %s", (html, expected) => {
    expect(trimBlankEdges(html)).toBe(expected);
  });

  it.each([
    "<p>A</p><p></p><p><br></p><p>&nbsp;</p><br><p>B</p>", // I-83: blank lines between content
    "\n<p>A</p>\n", // whitespace alone is not a blank line
    "&nbsp;A",
    '<div style="height:20px;background:#c00"></div><p>A</p>', // drawn, though empty
    '<style>.bar{height:9px}</style><p>A</p><div class="bar"></div>',
    "<p><!--[if mso]>x<![endif]--></p><p>A</p>",
    '<p><img src="cid:a"></p><p>A</p><table><tr><td></td></tr></table>',
    "<p></p><p><br></p>", // nothing but blank lines
    "",
  ])("keeps %s", (html) => {
    expect(trimBlankEdges(html)).toBe(html);
  });
});
