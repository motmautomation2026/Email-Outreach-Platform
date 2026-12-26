// I-100 / ADR-0029: the document editor (toolbar, paste, code view, Clean HTML).
// jsdom has no editing engine (no execCommand), so edits are made on the
// iframe's DOM directly and the editor's own DOM fallback inserts content.
import { readFileSync } from "node:fs";
import path from "node:path";
import * as React from "react";
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import {
  DocumentEmailEditor,
  UNSUBSCRIBE_LINK_HTML,
} from "@/components/email-editor/document-email-editor";
import { buildSrcDoc } from "@/components/email-editor/email-preview-pane";
import { editableTextNodes } from "@/components/email-editor/html-document";
import type { EmailBodyEditorHandle } from "@/components/email-editor/rich-text-editor";

const fixture = (dir: string, name: string) =>
  readFileSync(path.resolve(__dirname, "../../../tests/fixtures", dir, name), "utf8");

function setup(initial: string, props: Partial<React.ComponentProps<typeof DocumentEmailEditor>> = {}) {
  const onChange = vi.fn();
  const onFile = vi.fn();
  const ref = React.createRef<EmailBodyEditorHandle>();
  function Harness() {
    const [value, setValue] = React.useState(initial);
    return (
      <DocumentEmailEditor
        ref={ref}
        value={value}
        onChange={(html) => {
          setValue(html);
          onChange(html);
        }}
        onFile={onFile}
        previewOpen={false}
        onPreviewToggle={vi.fn()}
        {...props}
      />
    );
  }
  render(<Harness />);
  const frame = screen.getByTitle("Email body") as HTMLIFrameElement;
  const doc = frame.contentDocument!;
  const last = () => onChange.mock.calls.at(-1)?.[0] as string;
  return { onChange, onFile, ref, doc, frame, last };
}

// Puts the caret at the end of the first text node containing `text`.
function caretAfter(doc: Document, text: string) {
  const node = editableTextNodes(doc.body).find((n) => n.data.includes(text))!;
  const range = doc.createRange();
  const at = node.data.indexOf(text) + text.length;
  range.setStart(node, at);
  range.collapse(true);
  doc.getSelection()!.removeAllRanges();
  doc.getSelection()!.addRange(range);
  fireEvent(doc, new Event("selectionchange"));
}

// Selects from the start of the text `from` to the end of the text `to`.
function select(doc: Document, from: string, to: string) {
  const nodes = editableTextNodes(doc.body);
  const range = doc.createRange();
  range.setStart(nodes.find((n) => n.data === from)!, 0);
  range.setEnd(nodes.find((n) => n.data === to)!, to.length);
  doc.getSelection()!.removeAllRanges();
  doc.getSelection()!.addRange(range);
  fireEvent(doc, new Event("selectionchange"));
}

function paste(doc: Document, data: Record<string, string>) {
  const event = new Event("paste", { bubbles: true, cancelable: true });
  Object.defineProperty(event, "clipboardData", { value: { getData: (type: string) => data[type] ?? "" } });
  act(() => {
    doc.body.dispatchEvent(event);
  });
}

const toolbar = () => within(screen.getByRole("toolbar", { name: "Email tools" }));

describe("DocumentEmailEditor", () => {
  it("shows the email and reports no change until it is edited", () => {
    const html = fixture("email-editor", "stancor-two-column.html");
    const { doc, onChange } = setup(html);
    expect(doc.body.textContent).toContain("Cut-to-length");
    act(() => {
      doc.defaultView!.dispatchEvent(new Event("blur"));
    });
    expect(onChange).not.toHaveBeenCalled();
  });

  it("saves a one-word edit as only that change, once typing pauses", () => {
    vi.useFakeTimers();
    try {
      const html = fixture("email-editor", "alan-scott-banners.html");
      const { doc, last } = setup(html);
      const node = editableTextNodes(doc.body).find((n) => n.data.includes("handheld"))!;
      node.data = node.data.replace("handheld", "pocket");
      act(() => {
        doc.dispatchEvent(new Event("input"));
        vi.advanceTimersByTime(300);
      });
      expect(last()).toBe(html.replace("handheld", "pocket"));
    } finally {
      vi.useRealTimers();
    }
  });

  it("has the toolbar in order, below the body", () => {
    setup("<p>Hi</p>");
    const names = toolbar()
      .getAllByRole("button")
      .map((b) => b.getAttribute("aria-label") ?? b.textContent);
    expect(names).toEqual([
      "Text formatting",
      "Insert variable in body",
      "Link",
      "Insert an image",
      "Button",
      "Emoji",
      "Insert unsubscribe link",
      "Attach a file",
      "Clean HTML",
      "Code view",
      "Desktop width",
      "Mobile width",
      "Preview",
    ]);
  });

  it("inserts a variable at the cursor", () => {
    const { doc, last } = setup("<p>Hi there</p>");
    caretAfter(doc, "Hi ");
    fireEvent.click(toolbar().getByRole("button", { name: "Insert variable in body" }));
    fireEvent.click(screen.getByRole("button", { name: "First name" }));
    expect(last()).toBe("<p>Hi {{first_name}}there</p>");
  });

  it("maps Instantly variables on paste into existing text", () => {
    const { doc, last } = setup("<p>Hello</p>");
    caretAfter(doc, "Hello");
    paste(doc, { "text/html": "<!--StartFragment--><b>{{firstName}}</b><!--EndFragment-->" });
    expect(last()).toBe("<p>Hello<b>{{first_name}}</b></p>");
  });

  it("keeps a whole pasted email exactly when the body is empty", () => {
    const instantly = fixture("email-editor", "instantly-export.html");
    const { doc, last } = setup("");
    paste(doc, { "text/html": `<meta charset="utf-8">${instantly}` });
    expect(last()).toBe(instantly.replace(/\{\{firstName\}\}/g, "{{first_name}}").replace("{{companyName}}", "{{company}}"));
  });

  it("keeps a pasted full document with its <style> when the body is empty", () => {
    const mailchimp = fixture("email-html", "mailchimp-responsive.html");
    const { doc, last } = setup("");
    paste(doc, { "text/plain": mailchimp });
    expect(last()).toContain("<style");
    expect(last()).toBe(mailchimp);
  });

  it("inserts the unsubscribe link and an emoji at the cursor", () => {
    const { doc, last } = setup("<p>Bye</p>");
    caretAfter(doc, "Bye");
    fireEvent.click(toolbar().getByRole("button", { name: "Insert unsubscribe link" }));
    expect(last()).toBe(`<p>Bye${UNSUBSCRIBE_LINK_HTML}</p>`);
    fireEvent.click(toolbar().getByRole("button", { name: "Emoji" }));
    fireEvent.click(screen.getByRole("option", { name: "👋" }));
    expect(last()).toContain("</a>👋</p>");
  });

  it("shows the placeholder over an empty body, never inside it", () => {
    const { doc } = setup("");
    const hint = screen.getByText("Write your email…");
    expect(doc.body.contains(hint)).toBe(false);
    expect(doc.body.hasAttribute("data-placeholder")).toBe(false);
    expect(doc.head.querySelector("style[data-outly-editor]")!.textContent).not.toContain("::before");
    doc.body.innerHTML = "<p>Hi</p>";
    fireEvent.input(doc.body);
    expect(screen.queryByText("Write your email…")).toBeNull();
    doc.body.innerHTML = "<p><br></p>";
    fireEvent.input(doc.body);
    expect(screen.getByText("Write your email…")).toBeTruthy();
  });

  it("gives a blank body its first <p> on focus, but never rewraps a stored body", () => {
    const blank = setup("");
    fireEvent.focus(blank.doc.body);
    expect(blank.doc.body.innerHTML).toBe("<p><br></p>");
    fireEvent.blur(blank.doc.defaultView!);
    expect(blank.onChange).not.toHaveBeenCalled(); // still blank: unchanged
  });

  it("focus and blur never add a second empty <p>", () => {
    const { doc, onChange } = setup("");
    for (let i = 0; i < 3; i++) {
      fireEvent.focus(doc.body);
      fireEvent.input(doc.body);
      fireEvent.blur(doc.defaultView!);
    }
    expect(doc.body.innerHTML).toBe("<p><br></p>");
    expect(onChange).not.toHaveBeenCalled();
  });

  it("a paste or insert into an empty body replaces the placeholder <p>", () => {
    const pasted = setup("");
    fireEvent.focus(pasted.doc.body);
    paste(pasted.doc, { "text/html": "<!--StartFragment--><div>Dear Sam</div><!--EndFragment-->" });
    expect(pasted.last()).toBe("<div>Dear Sam</div>");
    cleanup();
    const image = setup("");
    fireEvent.focus(image.doc.body);
    act(() => image.ref.current!.insertImage("a@outly", "a.jpg", undefined, 1600));
    expect(image.last()).toMatch(/^<p><img [^>]*><\/p>$/);
    cleanup();
    const link = setup("");
    fireEvent.focus(link.doc.body);
    fireEvent.click(toolbar().getByRole("button", { name: "Insert unsubscribe link" }));
    expect(link.last()).toBe(`<p>${UNSUBSCRIBE_LINK_HTML}</p>`);
  });

  it("a paste over the whole selected text leaves no empty <p> behind", () => {
    const { doc, last } = setup("<p>One</p><p>Two</p><p>Three</p>");
    select(doc, "One", "Three");
    paste(doc, { "text/html": "<div>Dear Sam</div>" });
    expect(last()).toBe("<div>Dear Sam</div>");
    fireEvent.keyDown(doc.body, { key: "z", ctrlKey: true });
    expect(last()).toBe("<p>One</p><p>Two</p><p>Three</p>");
  });

  it("a paste over some lines leaves no empty <p>, and keeps blank lines around it", () => {
    const { doc, last } = setup("<p>Top</p><p><br></p><p>One</p><p>Two</p><p><br></p><p>End</p>");
    select(doc, "One", "Two");
    paste(doc, { "text/html": "<div>New</div>" });
    expect(last()).toBe("<p>Top</p><p><br></p><div>New</div><p><br></p><p>End</p>");
  });

  it("an inline insert over selected lines stays in its line", () => {
    const { doc, last } = setup("<p>Top</p><p>One</p><p>Two</p>");
    select(doc, "One", "Two");
    fireEvent.click(toolbar().getByRole("button", { name: "Insert unsubscribe link" }));
    expect(last()).toBe(`<p>Top</p><p>${UNSUBSCRIBE_LINK_HTML}</p>`);
  });

  it("uses the preview's base styles, and none for a full email document", () => {
    const { doc } = setup("<p>A</p><p></p><p>B</p>");
    const base = doc.head.querySelector("style[data-outly-editor=base]")!.textContent!;
    expect(base).toContain("p{margin:");
    expect(buildSrcDoc("<p>A</p>")).toContain(`<style>${base}</style>`);
    cleanup();
    const full = setup(fixture("email-html", "mailchimp-responsive.html"));
    expect(full.doc.head.querySelector("style[data-outly-editor=base]")).toBeNull();
    // The editor's own CSS never sets a margin, padding, font or line height.
    const own = full.doc.head.querySelector("style[data-outly-editor=tools]")!.textContent!;
    expect(own).not.toMatch(/margin|padding|font|line-height/);
  });

  it("does not touch a stored body without blocks when it is focused", () => {
    const { doc, onChange } = setup("Hi<br>there");
    fireEvent.focus(doc.body);
    fireEvent.input(doc.body);
    fireEvent.blur(doc.defaultView!);
    expect(doc.body.innerHTML).toBe("Hi<br>there");
    expect(onChange).not.toHaveBeenCalled();
  });

  it("Ctrl+Z right after an insert takes it out again", () => {
    const { doc, last } = setup("<p>Bye</p>");
    caretAfter(doc, "Bye");
    fireEvent.click(toolbar().getByRole("button", { name: "Insert unsubscribe link" }));
    expect(last()).toBe(`<p>Bye${UNSUBSCRIBE_LINK_HTML}</p>`);
    fireEvent.keyDown(doc.body, { key: "z", ctrlKey: true });
    expect(last()).toBe("<p>Bye</p>");
  });

  it("does not offer the unsubscribe link for reference emails", () => {
    setup("<p>Hi</p>", { unsubscribeDisabled: true });
    expect(toolbar().getByRole("button", { name: "Insert unsubscribe link" })).toBeDisabled();
  });

  it("inserts an uploaded image as its own block, styled, saved as cid:", () => {
    const { doc, ref, last } = setup("<p>Before</p>");
    caretAfter(doc, "Before");
    act(() => ref.current!.insertImage("img-1@outly", "photo.jpg", "https://signed.example/a?t=1", 1600));
    expect(last()).toBe(
      '<p>Before</p><p><img src="cid:img-1@outly" alt="photo.jpg" width="600" style="display:block;max-width:100%;height:auto;border:0"></p>',
    );
    // The editor shows the display URL.
    expect(doc.body.querySelector("img")!.getAttribute("src")).toBe("https://signed.example/a?t=1");
  });

  it.each([
    ["dirak logo.png", 1200, 200], // a logo: at most 200
    ["Logo.png", 150, 150],
    ["Logo.png", undefined, 200],
    ["badge.png", 180, 180], // small: its own size
    ["photo.jpg", undefined, 600],
  ])("inserts %s (%s px wide) at %i px (I-107)", (name, natural, width) => {
    const { ref, last } = setup("<p>Hi</p>");
    act(() => ref.current!.insertImage("img-1@outly", name, undefined, natural));
    expect(last()).toContain(`width="${width}" style="display:block;max-width:100%;height:auto;border:0"`);
  });

  const BLOCK = "display:block;max-width:100%;height:auto;border:0";
  const picture = (attrs: string) => `<p>Hi</p><p><img src="https://e.com/a.png" alt="a" ${attrs}></p>`;

  it("saves a handle drag as the width (I-107)", () => {
    const { doc, last, onChange } = setup(picture(`width="600" style="${BLOCK}"`));
    fireEvent.click(doc.querySelector("img")!);
    const grip = screen.getByTitle("Drag to resize");
    grip.setPointerCapture = vi.fn(); // not in jsdom
    fireEvent(grip, new MouseEvent("pointerdown", { clientX: 600, bubbles: true }));
    expect(grip.setPointerCapture).toHaveBeenCalled();
    fireEvent(grip, new MouseEvent("pointermove", { clientX: 250, bubbles: true }));
    fireEvent(grip, new Event("lostpointercapture"));
    expect(last()).toBe(picture(`width="250" style="${BLOCK}"`));
    // Released: moving on (to Save) changes nothing.
    fireEvent(grip, new MouseEvent("pointermove", { clientX: 900, bubbles: true }));
    fireEvent.blur(doc.defaultView!);
    expect(onChange).toHaveBeenCalledTimes(1);
  });

  it("saves size presets and a typed width, limited to 24-600 px (I-107)", () => {
    const { doc, last, onChange } = setup(picture(`width="600" style="${BLOCK}"`));
    expect(screen.queryByRole("group", { name: "Image size" })).toBeNull();
    fireEvent.click(doc.querySelector("img")!);
    const field = screen.getByLabelText("Width in pixels") as HTMLInputElement;
    fireEvent.blur(field);
    fireEvent.blur(doc.defaultView!); // selecting is not an edit
    expect(onChange).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Original" })).toBeDisabled(); // not loaded
    fireEvent.click(screen.getByRole("button", { name: "Small" }));
    expect(last()).toBe(picture(`width="150" style="${BLOCK}"`));
    expect(field.value).toBe("150");
    fireEvent.change(field, { target: { value: "210" } });
    fireEvent.keyDown(field, { key: "Enter" });
    expect(last()).toBe(picture(`width="210" style="${BLOCK}"`));
    fireEvent.change(field, { target: { value: "5000" } });
    fireEvent.blur(field);
    expect(last()).toBe(picture(`width="600" style="${BLOCK}"`));
    Object.defineProperty(doc.querySelector("img")!, "naturalWidth", { value: 320 });
    fireEvent.click(screen.getByRole("button", { name: "Medium" }));
    fireEvent.click(screen.getByRole("button", { name: "Original" }));
    expect(last()).toBe(picture(`width="320" style="${BLOCK}"`));
  });

  it("a new width replaces sizes in the style and the height attribute (I-107)", () => {
    const { doc, last } = setup(
      picture('width="600" height="200" style="width: 600px; Height:200px; max-width:500px; mso-x:1; color:#ff0000"'),
    );
    fireEvent.click(doc.querySelector("img")!);
    fireEvent.click(screen.getByRole("button", { name: "Medium" }));
    expect(last()).toBe(picture('width="300" style=" mso-x:1; color:#ff0000;max-width:100%;height:auto"'));
  });

  it("inserts an icon in line at its own width", () => {
    const { doc, ref, last } = setup("<p>Call us</p>");
    caretAfter(doc, "Call");
    act(() => ref.current!.insertImage("icon@outly", "phone.png", undefined, 24));
    expect(last()).toBe('<p>Call<img src="cid:icon@outly" alt="phone.png" width="24"> us</p>');
  });

  it("inserts a bulletproof button with its Outlook fallback", () => {
    const { doc, last } = setup("<p>Hi</p>");
    caretAfter(doc, "Hi");
    fireEvent.click(toolbar().getByRole("button", { name: "Button" }));
    fireEvent.change(screen.getByLabelText("Button text"), { target: { value: "Book a call" } });
    fireEvent.change(screen.getByLabelText("Button link"), { target: { value: "example.com/book" } });
    fireEvent.click(screen.getByRole("button", { name: "Insert button" }));
    expect(last()).toContain("<!--[if mso]><v:roundrect");
    expect(last()).toContain('data-outly-button=""');
    expect(last()).toContain('href="https://example.com/book"');
  });

  it("code view shows the stored HTML exactly and its edits come back", () => {
    const html = fixture("email-html", "outlook-word.html");
    const { onChange } = setup(html);
    fireEvent.click(toolbar().getByRole("button", { name: "Code view" }));
    const textarea = screen.getByLabelText("HTML source") as HTMLTextAreaElement;
    expect(textarea.value).toBe(html);
    fireEvent.change(textarea, { target: { value: html.replace("Hello", "Hi") } });
    expect(onChange).toHaveBeenLastCalledWith(html.replace("Hello", "Hi"));
    fireEvent.click(toolbar().getByRole("button", { name: "Back to the editor" }));
    const doc = (screen.getByTitle("Email body") as HTMLIFrameElement).contentDocument!;
    expect(doc.body.textContent).toContain("Hi {{first_name}}");
  });

  it("Clean HTML previews first, applies, and can be undone", () => {
    const dirty = '<div dir="ltr" class="gmail_default" id="x"><p>Hi <span style="color:#c00">there</span></p></div>';
    const { last } = setup(dirty);
    fireEvent.click(toolbar().getByRole("button", { name: "Clean HTML" }));
    const panel = screen.getByRole("region", { name: "Clean HTML" });
    expect(within(panel).getByTitle("Before cleaning")).toBeInTheDocument();
    fireEvent.click(within(panel).getByRole("button", { name: "Apply" }));
    expect(last()).toBe('<p>Hi <span style="color:#c00">there</span></p>');
    fireEvent.click(screen.getByRole("button", { name: "Undo" }));
    expect(last()).toBe(dirty);
  });

  it("is not editable when read-only", () => {
    const { doc } = setup("<p>Hi</p>", { readOnly: true });
    expect(doc.body.contentEditable).toBe("false");
    expect(toolbar().getByRole("button", { name: "Insert unsubscribe link" })).toBeDisabled();
  });
});
