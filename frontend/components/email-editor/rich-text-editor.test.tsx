import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import * as React from "react";
import { describe, expect, it, vi } from "vitest";

import { EmailBodyEditor, type EditorMode } from "@/components/email-editor/rich-text-editor";

function Harness({
  initial = "<p>Hello</p>",
  initialMode = "visual",
  onValue,
  onAdvancedPaste,
}: {
  initial?: string;
  initialMode?: EditorMode;
  onValue?: (html: string) => void;
  onAdvancedPaste?: (html: string) => void;
}) {
  const [value, setValue] = React.useState(initial);
  const [mode, setMode] = React.useState<EditorMode>(initialMode);
  return (
    <>
      <EmailBodyEditor
        value={value}
        onChange={(html) => {
          setValue(html);
          onValue?.(html);
        }}
        mode={mode}
        onModeChange={setMode}
        onAdvancedPaste={onAdvancedPaste}
      />
      <output data-testid="value">{value}</output>
    </>
  );
}

describe("EmailBodyEditor", () => {
  it("renders the toolbar with every formatting control", async () => {
    render(<Harness />);
    await screen.findByRole("toolbar", { name: /email formatting/i });
    for (const name of [
      /^font$/i,
      /font size/i,
      /^bold$/i,
      /^italic$/i,
      /^underline$/i,
      /text color/i,
      /clear formatting/i,
      /align left/i,
      /align center/i,
      /align right/i,
      /numbered list/i,
      /bulleted list/i,
      /^link$/i,
      /edit html source/i,
      /more formatting/i,
      /insert variable in body/i,
    ]) {
      expect(screen.getAllByLabelText(name).length).toBeGreaterThan(0);
    }
  });

  it("never rewrites the stored HTML just by mounting", async () => {
    const onValue = vi.fn();
    render(<Harness initial="<p>Hi   there </p><p></p>" onValue={onValue} />);
    await screen.findByRole("toolbar", { name: /email formatting/i });
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(onValue).not.toHaveBeenCalled();
    expect(screen.getByTestId("value")).toHaveTextContent("<p>Hi there </p><p></p>");
  });

  it("switches to HTML source, edits it, and returns to the visual editor", async () => {
    const user = userEvent.setup();
    render(<Harness initial="<p>Hello</p>" />);
    await screen.findByRole("toolbar", { name: /email formatting/i });

    await user.click(screen.getByRole("button", { name: /edit html source/i }));
    const textarea = await screen.findByLabelText("HTML source");
    expect(textarea).toHaveValue("<p>Hello</p>");

    await user.clear(textarea);
    await user.click(textarea);
    await user.paste("<p>Edited <strong>bold</strong></p>");
    expect(screen.getByTestId("value")).toHaveTextContent("<p>Edited <strong>bold</strong></p>");

    await user.click(screen.getByRole("button", { name: /switch to visual editor/i }));
    await waitFor(() => {
      expect(document.querySelector(".ProseMirror")).toHaveTextContent("Edited bold");
    });
  });

  it("inserts a variable at the cursor in source mode", async () => {
    const user = userEvent.setup();
    render(<Harness initial="<p>Hi </p>" initialMode="source" />);
    const textarea = await screen.findByLabelText("HTML source");
    // Caret to just before "</p>": click puts it at the end, then step back 4.
    await user.click(textarea);
    await user.keyboard("{End}{ArrowLeft}{ArrowLeft}{ArrowLeft}{ArrowLeft}");

    await user.click(screen.getByRole("button", { name: /insert variable in body/i }));
    await user.click(await screen.findByRole("button", { name: "First name" }));

    expect(screen.getByTestId("value")).toHaveTextContent("<p>Hi {{first_name}}</p>");
  });

  it("adds a fallback to an inserted variable", async () => {
    const user = userEvent.setup();
    render(<Harness initial="" initialMode="source" />);
    await screen.findByLabelText("HTML source");

    await user.click(screen.getByRole("button", { name: /insert variable in body/i }));
    await user.type(await screen.findByLabelText(/fallback if empty/i), "there");
    await user.click(screen.getByRole("button", { name: "First name" }));

    expect(screen.getByTestId("value")).toHaveTextContent("{{first_name|there}}");
  });

  it("keeps a pasted table in the visual editor with its layout (I-98)", async () => {
    const onAdvancedPaste = vi.fn();
    render(<Harness initial="" onAdvancedPaste={onAdvancedPaste} />);
    const body = await screen.findByLabelText("Email body");
    const table =
      '<table cellpadding="0"><tbody><tr><td style="width: 24px" valign="top">▸</td><td>Laser cutting</td></tr></tbody></table>';
    fireEvent.paste(body, {
      clipboardData: {
        getData: (type: string) =>
          type === "text/html"
            ? `<html><body><!--StartFragment-->Dear {{firstName}},${table}<!--EndFragment--></body></html>`
            : "",
      },
    });
    await waitFor(() => expect(screen.getByTestId("value")).toHaveTextContent(table));
    expect(screen.getByTestId("value")).toHaveTextContent("Dear {{first_name}},");
    expect(onAdvancedPaste).not.toHaveBeenCalled();
  });

  it("keeps a layout the visual editor can't show exactly, as HTML", async () => {
    const onAdvancedPaste = vi.fn();
    render(<Harness initial="" onAdvancedPaste={onAdvancedPaste} />);
    const body = await screen.findByLabelText("Email body");
    const layout = "<style>.x{color:red}</style><table><tr><td class=\"x\">▸</td></tr></table>";
    fireEvent.paste(body, {
      clipboardData: { getData: (type: string) => (type === "text/html" ? layout : "") },
    });
    await waitFor(() => expect(onAdvancedPaste).toHaveBeenCalledWith(layout));
    // The visual editor did not take the paste.
    expect(screen.getByTestId("value")).toHaveTextContent(/^$/);
  });

  it("puts a pasted layout between the blocks around the cursor", async () => {
    const onAdvancedPaste = vi.fn();
    render(<Harness initial="<p>Before</p>" onAdvancedPaste={onAdvancedPaste} />);
    const body = await screen.findByLabelText("Email body");
    const sig = '<style>.sig{color:red}</style><div class="sig">Sig</div>';
    fireEvent.paste(body, {
      clipboardData: { getData: (type: string) => (type === "text/html" ? sig : "") },
    });
    await waitFor(() => expect(onAdvancedPaste).toHaveBeenCalledWith(`<p>Before</p>${sig}`));
  });

  it("maps merge tags pasted into the HTML source", async () => {
    render(<Harness initial="" initialMode="source" />);
    const textarea = await screen.findByLabelText("HTML source");
    fireEvent.paste(textarea, {
      clipboardData: { getData: () => "<p>Hi %FIRSTNAME% at [Company Name]</p>" },
    });
    expect(screen.getByTestId("value")).toHaveTextContent(
      "<p>Hi {{first_name}} at {{company}}</p>",
    );
  });
});
