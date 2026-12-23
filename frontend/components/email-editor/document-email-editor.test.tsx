// I-100 / ADR-0029: the document editor (toolbar, paste, code view, Clean HTML).
// jsdom has no editing engine (no execCommand), so edits are made on the
// iframe's DOM directly and the editor's own DOM fallback inserts content.
import { readFileSync } from "node:fs";
import path from "node:path";
import * as React from "react";
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import {
  DocumentEmailEditor,
  UNSUBSCRIBE_LINK_HTML,
} from "@/components/email-editor/document-email-editor";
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
      '<p>Before</p><p><img src="cid:img-1@outly" alt="photo.jpg" width="240" style="display:block;max-width:100%;height:auto;border:0"></p>',
    );
    // The editor shows the display URL.
    expect(doc.body.querySelector("img")!.getAttribute("src")).toBe("https://signed.example/a?t=1");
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
