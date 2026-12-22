// I-88 / ADR-0025: pasted real-world email HTML is kept, never simplified.
// Fixtures: tests/fixtures/email-html (anonymised), shared with the backend tests.
import { readdirSync, readFileSync } from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

import {
  analyzePastedHtml,
  describeVisualLoss,
  findExpiringImages,
  findTextVariables,
  mapMergeTags,
  normalizeThroughEditor,
  replaceImageSrc,
  replaceTextVariables,
  roundTripsCleanly,
} from "@/components/email-editor/email-html";
import { buildSrcDoc } from "@/components/email-editor/email-preview-pane";
import { highlightHtml } from "@/components/email-editor/html-code-editor";

const DIR = path.resolve(__dirname, "../../../tests/fixtures/email-html");
const NAMES = readdirSync(DIR).filter((name) => name.endsWith(".html")).sort();
const fixture = (name: string) => readFileSync(path.join(DIR, name), "utf8");

describe("real-world fixtures", () => {
  it("has the five fixtures", () => {
    expect(NAMES).toEqual([
      "gmail-signature.html",
      "hand-written.html",
      "instantly-paste.html",
      "mailchimp-responsive.html",
      "outlook-word.html",
    ]);
  });

  it.each(NAMES)("%s: a paste is kept exactly and goes to HTML mode", (name) => {
    const source = fixture(name);
    const pasted = analyzePastedHtml(source);
    expect(pasted.advanced).toBe(true);
    // Nothing but merge-tag mapping changes the pasted HTML.
    expect(pasted.html).toBe(mapMergeTags(source));
    expect(roundTripsCleanly(pasted.html)).toBe(false);
  });

  it.each(NAMES)("%s: the visual editor would lose layout, and the loss is listed", (name) => {
    const source = fixture(name);
    const lost = describeVisualLoss(source, normalizeThroughEditor(source) ?? "");
    expect(lost.length).toBeGreaterThan(0);
    expect(lost.some((item) => /table/.test(item))).toBe(true);
  });

  it("lists the Instantly paste's flattened table rows (the Stancor bug)", () => {
    const source = fixture("instantly-paste.html");
    const lost = describeVisualLoss(source, normalizeThroughEditor(source) ?? "");
    expect(lost).toEqual(expect.arrayContaining(["1 table", "6 table cells"]));
  });

  it("lists Outlook conditional comments and <style> blocks", () => {
    const source = fixture("mailchimp-responsive.html");
    const lost = describeVisualLoss(source, normalizeThroughEditor(source) ?? "");
    expect(lost).toEqual(expect.arrayContaining(["1 <style> block"]));
    expect(lost.some((item) => /Outlook conditional comments/.test(item))).toBe(true);
  });
});

describe("simple pastes stay in the visual editor", () => {
  it.each([
    ["plain paragraphs", "<p>Hi {{first_name}},</p><p>Thanks!</p>"],
    ["Gmail's bare wrapper divs", '<div dir="ltr"><div>Hi there,</div><div>Thanks</div></div>'],
    [
      "Google Docs spans with margins",
      '<meta charset="utf-8"><b style="font-weight:normal;" id="docs-internal-guid-1"><p dir="ltr" style="line-height:1.38;margin-top:0pt;margin-bottom:0pt;"><span style="font-size:11pt;font-family:Arial;color:#000000;">Hello</span></p></b>',
    ],
  ])("%s", (_label, html) => {
    expect(analyzePastedHtml(html).advanced).toBe(false);
  });
});

describe("mapMergeTags", () => {
  it.each([
    ["{{firstName}}", "{{first_name}}"],
    ["{{FirstName}}", "{{first_name}}"],
    ["{{first_name}}", "{{first_name}}"],
    ["{{ First Name }}", "{{first_name}}"],
    ["{first_name}", "{{first_name}}"],
    ["[First Name]", "{{first_name}}"],
    ["%FIRSTNAME%", "{{first_name}}"],
    ["{{lastName}} [Last Name] %LASTNAME%", "{{last_name}} {{last_name}} {{last_name}}"],
    ["{{companyName}} [Company] %COMPANY%", "{{company}} {{company}} {{company}}"],
    ["{{email}} {{phoneNumber}} [Website]", "{{email}} {{phone}} {{website}}"],
    ["{{firstName|there}}", "{{first_name|there}}"],
    ["{{FirstName | there }}", "{{first_name|there}}"],
    ["{{accountManager}}", "{{accountManager}}"], // unknown: kept, flagged on save
    ["[Book a call]", "[Book a call]"],
    ["50%OFF%", "50%OFF%"],
    ["*|FNAME|* *|LNAME|* *|COMPANY|*", "{{first_name}} {{last_name}} {{company}}"],
    ["*|EMAIL|* *|MC:SUBJECT|*", "{{email}} *|MC:SUBJECT|*"],
  ])("%s -> %s", (input, output) => {
    expect(mapMergeTags(input)).toBe(output);
  });

  it("leaves CSS braces alone", () => {
    const css = "<style>.a{color:red} @media (max-width:600px){.b{display:none}}</style>";
    expect(mapMergeTags(`${css}<p>{firstName}</p>`)).toBe(`${css}<p>{{first_name}}</p>`);
  });

  it("maps tags inside attributes too", () => {
    expect(mapMergeTags('<a href="mailto:%EMAIL%">x</a>')).toBe('<a href="mailto:{{email}}">x</a>');
  });
});

describe("variables typed as text", () => {
  it("finds the Instantly chip label and replaces it", () => {
    const source = fixture("instantly-paste.html");
    expect(findTextVariables(source)).toEqual(["First Name"]);
    expect(replaceTextVariables(source)).toContain("<div>Dear {{first_name}} ,</div>");
  });

  it.each([
    ["<p>Hi Last Name,</p>", "<p>Hi {{last_name}},</p>", ["Last Name"]],
    ["<p>Hello, First Name</p>", "<p>Hello, {{first_name}}</p>", ["First Name"]],
    ["<p>at (Company Name)</p>", "<p>at {{company}}</p>", ["Company Name"]],
    ["<p>&lt;first name&gt;</p>", "<p>{{first_name}}</p>", ["First Name"]],
  ])("%s", (html, replaced, labels) => {
    expect(findTextVariables(html)).toEqual(labels);
    expect(replaceTextVariables(html)).toBe(replaced);
  });

  it("does not flag ordinary text", () => {
    expect(findTextVariables("<p>Please enter your first name below.</p>")).toEqual([]);
  });
});

describe("images that expire or block hot-linking", () => {
  it("flags the Gmail signature photo and replaces its source", () => {
    const source = fixture("gmail-signature.html");
    const [src] = findExpiringImages(source);
    expect(src).toBe("https://lh3.googleusercontent.com/a1b2c3d4e5f6/photo.png");
    const replaced = replaceImageSrc(source, src, "cid:photo-1");
    expect(replaced).toContain('<img src="cid:photo-1" width="72"');
    expect(findExpiringImages(replaced)).toEqual([]);
  });

  it("ignores other hosts and inline images", () => {
    expect(findExpiringImages(fixture("mailchimp-responsive.html"))).toEqual([]);
    expect(findExpiringImages('<img src="cid:a"><img src="https://drive.google.com/uc?id=1">')).toEqual([
      "https://drive.google.com/uc?id=1",
    ]);
  });
});

describe("highlightHtml", () => {
  it("escapes the source so it can never become markup", () => {
    const out = highlightHtml('<img src=x onerror="alert(1)"><!-- <script> -->a & b');
    expect(out).not.toMatch(/<img|<script/);
    expect(out).toContain("&lt;img");
    expect(out).toContain("a &amp; b");
  });

  it.each(NAMES)("%s: keeps every character", (name) => {
    const source = fixture(name);
    const el = document.createElement("pre");
    el.innerHTML = highlightHtml(source);
    expect(el.textContent).toBe(source);
  });
});

describe("preview document", () => {
  it("shows a full email document as sent, a fragment inside the default page", () => {
    const doc = fixture("mailchimp-responsive.html");
    expect(buildSrcDoc(doc)).toBe(doc);
    expect(buildSrcDoc(fixture("outlook-word.html"))).toBe(fixture("outlook-word.html"));
    const fragment = buildSrcDoc("<p>Hi</p>");
    expect(fragment.match(/<html/g)).toHaveLength(1);
    expect(fragment).toContain("<body><p>Hi</p></body>");
  });
});
