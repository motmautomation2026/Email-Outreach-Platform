// I-100 / ADR-0029: the document editor keeps pasted HTML exactly.
// Fixtures: the five I-88 ones (tests/fixtures/email-html) and four modelled on
// production (tests/fixtures/email-editor), shared with the backend tests.
import { readdirSync, readFileSync } from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

import {
  editableTextNodes,
  loadEmail,
  serializeEmail,
  splitEmailDocument,
} from "@/components/email-editor/html-document";

const ROOT = path.resolve(__dirname, "../../../tests/fixtures");
const FIXTURES = ["email-html", "email-editor"].flatMap((dir) =>
  readdirSync(path.join(ROOT, dir))
    .filter((name) => name.endsWith(".html"))
    .sort()
    .map((name) => ({ name, html: readFileSync(path.join(ROOT, dir, name), "utf8") })),
);
const byName = (name: string) => FIXTURES.find((f) => f.name === name)!.html;

function editorDoc(): Document {
  const frame = document.createElement("iframe");
  document.body.appendChild(frame);
  return frame.contentDocument!;
}

function features(html: string) {
  const d = new DOMParser().parseFromString(html, "text/html");
  const q = (s: string) => d.querySelectorAll(s).length;
  const comments = html.match(/<!--[\s\S]*?-->/g)?.length ?? 0;
  return {
    table: q("table"),
    td: q("td"),
    style: (html.match(/<style\b/gi) ?? []).length,
    comments,
    downlevel: (html.match(/<!\[(if|endif)/gi) ?? []).length,
    img: q("img"),
    link: q("a[href]"),
    styleAttr: (html.match(/\sstyle="/gi) ?? []).length,
    classAttr: q("[class]"),
    font: q("font"),
  };
}

// A word that occurs once in the source, so the expected edit is unambiguous.
function uniqueWord(html: string, doc: Document) {
  const words = editableTextNodes(doc.body).flatMap((n) => n.data.match(/[A-Za-z]{6,}/g) ?? []);
  return words.find((w) => html.split(w).length === 2 && !/^(firstName|companyName)$/.test(w))!;
}

function editWord(doc: Document, word: string, replacement: string) {
  const node = editableTextNodes(doc.body).find((n) => n.data.includes(word))!;
  node.data = node.data.replace(word, replacement);
}

const LARGE = (() => {
  let out = "";
  while (out.length < 50 * 1024) out += byName("stancor-two-column.html") + byName("alan-scott-banners.html");
  return `${out}<p>Postscript: unrepeated closing sentence.</p>`;
})();

describe("fixtures", () => {
  it("has the nine fixtures", () => {
    expect(FIXTURES.map((f) => f.name)).toEqual([
      "gmail-signature.html",
      "hand-written.html",
      "instantly-paste.html",
      "mailchimp-responsive.html",
      "outlook-word.html",
      "alan-scott-banners.html",
      "gmail-plain-signature.html",
      "instantly-export.html",
      "stancor-two-column.html",
    ]);
  });
});

describe.each([...FIXTURES, { name: "large-50kb", html: LARGE }])("$name", ({ html }) => {
  it("open -> save without edits is identical", () => {
    const doc = editorDoc();
    expect(serializeEmail(doc, loadEmail(doc, html))).toBe(html);
  });

  it("code view -> visual -> code is identical", () => {
    const doc = editorDoc();
    const once = serializeEmail(doc, loadEmail(doc, html));
    expect(serializeEmail(doc, loadEmail(doc, once))).toBe(html);
  });

  it("editing one word changes only that word", () => {
    const doc = editorDoc();
    const session = loadEmail(doc, html);
    expect(session.runs).not.toBeNull();
    const word = uniqueWord(html, doc);
    editWord(doc, word, "Edited & <new>");
    expect(serializeEmail(doc, session)).toBe(html.replace(word, "Edited &amp; &lt;new&gt;"));
  });

  it("a structural edit (bold) keeps every layout feature", () => {
    const doc = editorDoc();
    const session = loadEmail(doc, html);
    const block = doc.body.querySelector("td, p, div, li") ?? doc.body;
    block.appendChild(doc.createElement("b")).textContent = "New";
    const out = serializeEmail(doc, session);
    expect(features(out)).toEqual(features(html));
    // The document wrapper (head, <style>, body attributes) is kept byte for byte.
    const before = splitEmailDocument(html);
    const after = splitEmailDocument(out);
    expect(after.prefix).toBe(before.prefix);
    expect(after.suffix).toBe(before.suffix);
    expect(out).toContain("<b>New</b>");
  });
});

describe("uploaded images", () => {
  it("shows the display URL while editing and saves cid:", () => {
    const html = byName("alan-scott-banners.html");
    const doc = editorDoc();
    const session = loadEmail(doc, html, { "banner-top@outly": "https://signed.example/x?token=1&b=2" });
    const img = doc.body.querySelector("img")!;
    expect(img.getAttribute("src")).toBe("https://signed.example/x?token=1&b=2");
    // A structural edit goes through the serializer: cid: comes back, no URL.
    doc.body.appendChild(doc.createElement("p")).textContent = "PS";
    const out = serializeEmail(doc, session);
    expect(out).toContain('<img src="cid:banner-top@outly" alt="banner-top.jpg" width="600">');
    expect(out).not.toContain("signed.example");
    expect(out).not.toContain("data-outly-cid");
  });
});

describe("Word markup", () => {
  it("keeps <![if !supportLists]> after a structural edit", () => {
    const html = byName("outlook-word.html");
    const doc = editorDoc();
    const session = loadEmail(doc, html);
    doc.body.appendChild(doc.createElement("p")).textContent = "PS";
    const out = serializeEmail(doc, session);
    expect(out).toContain("<![if !supportLists]>");
    expect(out).toContain("<![endif]>");
    expect(out).not.toContain("<!--[if !supportLists]-->");
  });
});

describe("text runs that cannot be mapped", () => {
  it("saves through the serializer when the parser reorders text", () => {
    // Text directly inside <table> is moved before it by the parser.
    const html = "<table>stray<tr><td>Cell</td></tr></table>";
    const doc = editorDoc();
    const session = loadEmail(doc, html);
    expect(session.runs).toBeNull();
    editWord(doc, "Cell", "Changed");
    expect(serializeEmail(doc, session)).toContain("<td>Changed</td>");
  });
});
