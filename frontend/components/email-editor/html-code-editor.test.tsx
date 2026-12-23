import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { HIGHLIGHT_MAX_CHARS, HtmlCodeEditor } from "./html-code-editor";

const NOTE = "Colours off for large emails to keep typing fast";

function setup(value: string) {
  const onChange = vi.fn();
  const utils = render(<HtmlCodeEditor aria-label="HTML source" value={value} onChange={onChange} />);
  return { onChange, textarea: screen.getByLabelText("HTML source"), ...utils };
}

describe("HtmlCodeEditor", () => {
  it("colours the HTML of a normal email", () => {
    const { container, textarea } = setup('<p class="a">Hi</p>');
    expect(container.querySelector("pre span.text-sky-700")).not.toBeNull();
    expect(textarea).toHaveClass("text-transparent");
    expect(screen.queryByText(NOTE)).not.toBeInTheDocument();
  });

  it("turns colours off above the limit so typing stays fast, and says so", () => {
    const big = `<p>${"x".repeat(HIGHLIGHT_MAX_CHARS)}</p>`;
    const { container, textarea, onChange } = setup(big);
    expect(container.querySelector("pre")).toBeNull(); // no 20 KB+ overlay to re-render
    expect(textarea).not.toHaveClass("text-transparent"); // the text itself is visible
    expect(textarea).toHaveValue(big);
    expect(screen.getByText(NOTE)).toBeInTheDocument();
    expect(textarea).toHaveAccessibleDescription(NOTE);

    fireEvent.change(textarea, { target: { value: `${big}!` } });
    expect(onChange).toHaveBeenCalledWith(`${big}!`);
  });

  it("keeps the same textarea, and its focus, when an edit crosses the limit", () => {
    const { rerender, textarea } = setup("<p>Hi</p>");
    textarea.focus();
    const big = "x".repeat(HIGHLIGHT_MAX_CHARS + 1);
    rerender(<HtmlCodeEditor aria-label="HTML source" value={big} onChange={vi.fn()} />);
    expect(screen.getByLabelText("HTML source")).toBe(textarea);
    expect(document.activeElement).toBe(textarea);
    expect(screen.getByText(NOTE)).toBeInTheDocument();
  });

  it("brings colours back when the email gets small again", () => {
    const { rerender, container } = setup("x".repeat(HIGHLIGHT_MAX_CHARS + 1));
    expect(container.querySelector("pre")).toBeNull();
    rerender(<HtmlCodeEditor aria-label="HTML source" value="<p>Hi</p>" onChange={vi.fn()} />);
    expect(container.querySelector("pre span.text-sky-700")).not.toBeNull();
    expect(screen.queryByText(NOTE)).not.toBeInTheDocument();
  });
});
