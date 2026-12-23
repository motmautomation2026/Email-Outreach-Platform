// I-99: images as blocks, the email size, bulletproof buttons and the
// invisible-link warning.
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import * as React from "react";
import { describe, expect, it } from "vitest";

import {
  emailSizeBytes,
  findInvisibleLinks,
  normalizeThroughEditor,
  roundTripsCleanly,
} from "@/components/email-editor/email-html";
import { buttonMarkup } from "@/components/email-editor/email-button";
import {
  EmailBodyEditor,
  type EmailBodyEditorHandle,
} from "@/components/email-editor/rich-text-editor";

function Harness({ initial = "<p>Hello</p>" }: { initial?: string }) {
  const [value, setValue] = React.useState(initial);
  const ref = React.useRef<EmailBodyEditorHandle>(null);
  return (
    <>
      <EmailBodyEditor ref={ref} value={value} onChange={setValue} mode="visual" onModeChange={() => {}} />
      <button type="button" onClick={() => ref.current?.insertImage("photo1234", "Photo", "https://x/p.png", 2400)}>
        insert photo
      </button>
      <button type="button" onClick={() => ref.current?.insertImage("icon12345", "Icon", "https://x/i.png", 32)}>
        insert icon
      </button>
      <output data-testid="value">{value}</output>
    </>
  );
}

describe("inserting images", () => {
  it("puts each photo in its own block, never next to another image", async () => {
    const user = userEvent.setup();
    render(<Harness />);
    await screen.findByLabelText("Email body");
    await user.click(screen.getByRole("button", { name: "insert photo" }));
    await user.click(screen.getByRole("button", { name: "insert photo" }));
    const value = screen.getByTestId("value").textContent ?? "";
    const paragraphs = new DOMParser().parseFromString(value, "text/html").querySelectorAll("p");
    const withImages = Array.from(paragraphs).filter((p) => p.querySelector("img"));
    expect(withImages).toHaveLength(2);
    for (const p of withImages) expect(p.querySelectorAll("img")).toHaveLength(1);
    expect(value).toContain('src="cid:photo1234"');
  });

  it("keeps a small icon in line with the text, at its own size", async () => {
    const user = userEvent.setup();
    render(<Harness />);
    await screen.findByLabelText("Email body");
    await user.click(screen.getByRole("button", { name: "insert icon" }));
    const value = screen.getByTestId("value").textContent ?? "";
    expect(value).toMatch(/^<p>[^<]*<img [^>]*src="cid:icon12345"[^>]*>[^<]*Hello<\/p>$|^<p>Hello<img [^>]*src="cid:icon12345"/);
    expect(value).toContain('width="32"');
  });
});

describe("buttons", () => {
  const button = {
    text: "Watch SureMono in Action ▶",
    href: "https://example.com/demo?a=1&b=2",
    bg: "#e85d04",
    color: "#ffffff",
    radius: 6,
    padding: "12px 24px",
  };

  it("is a table-based button with an Outlook (VML) fallback, stable through the editor", () => {
    const html = buttonMarkup(button);
    expect(html).toMatch(/^<!--\[if mso\]><v:roundrect [^>]*href="https:\/\/example.com\/demo\?a=1&amp;b=2"/);
    expect(html).toContain('fillcolor="#e85d04"');
    expect(html).toContain("<!--[if !mso]><!--><table role=\"presentation\"");
    expect(html).toContain('<td align="center" bgcolor="#e85d04"');
    expect(html).toContain("Watch SureMono in Action ▶</a>");
    expect(html.endsWith("</table><!--<![endif]-->")).toBe(true);
    expect(normalizeThroughEditor(html)).toBe(html);
    expect(roundTripsCleanly(`<p>Hi</p>${html}<p>Bye</p>`)).toBe(true);
  });

  it("escapes the text and link", () => {
    const html = buttonMarkup({ ...button, text: 'A <b>"x"</b> & y', href: 'https://e.com/?q="<x>"' });
    expect(html).not.toContain("<b>");
    expect(normalizeThroughEditor(html)).toBe(html);
  });

  it("falls back to safe values for colours, radius and padding it doesn't know", () => {
    const html = buttonMarkup({ ...button, bg: "red;background:url(x)", radius: 999, padding: "1px" });
    expect(html).toContain('bgcolor="#2563eb"');
    expect(html).toContain("border-radius:24px");
    expect(html).toContain("padding:12px 24px");
  });

  it("is inserted from the toolbar and edited in place", async () => {
    const user = userEvent.setup();
    render(<Harness />);
    await screen.findByLabelText("Email body");
    await user.click(screen.getByRole("button", { name: "Button" }));
    await user.type(screen.getByLabelText("Button text"), "Book a call");
    await user.type(screen.getByLabelText("Button link"), "example.com/book");
    fireEvent.input(screen.getByLabelText("Button colour"), { target: { value: "#0b5394" } });
    await user.click(screen.getByRole("button", { name: /insert button/i }));
    await waitFor(() =>
      expect(screen.getByTestId("value")).toHaveTextContent('href="https://example.com/book"'),
    );
    const value = screen.getByTestId("value").textContent ?? "";
    expect(value).toContain('bgcolor="#0b5394"');
    expect(value).toContain("<!--[if mso]>");
    expect(value).toContain(">Book a call</a>");
  });
});

describe("invisible links", () => {
  it.each([
    ["white text, no background", '<p><a href="https://x"><span style="color: rgb(255, 255, 255);">Watch SureMono in Action ▶</span></a></p>'],
    ["white via the link style", '<p><a href="https://x" style="color:#fff">Watch</a></p>'],
    ["near-white", '<p><a href="https://x"><span style="color:#f8f8f8">Watch</span></a></p>'],
    ["white on a white cell", '<table><tr><td bgcolor="#ffffff"><a href="https://x" style="color:white">Go</a></td></tr></table>'],
  ])("flags %s", (_label, html) => {
    expect(findInvisibleLinks(html)).toHaveLength(1);
  });

  it.each([
    ["an ordinary link", '<p><a href="https://x">Watch</a></p>'],
    ["white set outside the link (clients colour links themselves)", '<div style="color:#fff"><a href="https://x">Go</a></div>'],
    ["white on a coloured cell", '<table><tr><td bgcolor="#e85d04"><a href="https://x" style="color:#ffffff">Go</a></td></tr></table>'],
    ["white with its own background", '<p><a href="https://x" style="color:#fff;background-color:#111">Go</a></p>'],
    ["the editor's button", buttonMarkup({ text: "Go", href: "https://x", bg: "#e85d04", color: "#ffffff", radius: 6, padding: "12px 24px" })],
  ])("does not flag %s", (_label, html) => {
    expect(findInvisibleLinks(html)).toEqual([]);
  });

  it("names the link text", () => {
    expect(
      findInvisibleLinks('<a href="https://x"><span style="color:#ffffff">Watch SureMono in Action ▶</span></a>'),
    ).toEqual(["Watch SureMono in Action ▶"]);
  });
});

describe("email size", () => {
  it("adds the body and every file", () => {
    expect(emailSizeBytes("<p>é</p>", [{ size_bytes: 1000 }, { size_bytes: 24 }])).toBe(9 + 1024);
  });
});
