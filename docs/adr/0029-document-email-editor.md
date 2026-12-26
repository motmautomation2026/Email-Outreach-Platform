# One document editor for email bodies (contenteditable), behind a flag

## Status

Accepted — 2026-12-23 (I-100 Phase 1, owner's request). Built behind `NEXT_PUBLIC_NEW_EMAIL_EDITOR` (default off). No migration, no new dependency. When the flag is off nothing changes: [ADR-0025](0025-lossless-email-html.md) and [ADR-0028](0028-inline-image-weight-block-images-buttons.md) describe the editor in use. When it is on, this editor replaces both of their editing modes; the sanitizer, preview, renderer and send path of ADR-0025 stay as they are.

## Context

The team finds the editor confusing (Visual mode, HTML mode, the "Edit text" panel, switch warnings) and keeps hitting formatting problems. The cause is the engine: Tiptap/ProseMirror re-models HTML into its schema and drops what the schema does not describe, so every real-world email (Instantly, Gmail signatures, Word) needed another mode or workaround (I-88, I-98, I-99).

Instantly, and Gmail's compose window, edit the HTML document itself: what is pasted is what is shown and what is sent.

## Decision

1. **Engine: the browser's own editing (contenteditable) in a sandboxed iframe, with our toolbar** — option (b). Measured against option (a), Jodit 4.22.3 (MIT, self-hosted), below. The iframe keeps the email's `<style>` blocks away from the app's CSS and the app's away from the email; it has `sandbox="allow-same-origin"` without `allow-scripts`, so nothing in an email runs while it is edited (the page scripts the document from outside). Behind it, the document it is written into starts with a Content-Security-Policy `<meta>` (`script-src 'none'; object-src 'none'; frame-src 'none'; form-action 'none'`, never saved); the e2e test "nothing in an email runs in the editor" checks both. WebKit delivers none of the page's listeners into a script-less document, so typing in Safari would not be saved; Safari gets the old editor (decision 7), and a fix (`allow-scripts` with the CSP as the only guard was tried on 2026-12-24 and reverted) is I-101, after a security review.
   - The placeholder ("Write your email…") is drawn by the page over the frame, on the first line's position; it is never in the editable document, takes no space and never holds the caret. A blank body gets its first `<p><br></p>` when it is focused (or emptied), so the caret, the placeholder and the first typed line share one line; a body emptied again saves as the blank value it was opened with.
2. **What is saved** (`components/email-editor/html-document.ts`):
   - The document wrapper (`<!DOCTYPE>`, `<html>`, `<head>` with its styles, `<body …>`, what follows `</body>`) is never editable and is written back as stored.
   - Opening and closing without an edit reports no change, so the stored HTML is kept byte for byte (Save stays disabled).
   - An edit that changes only text is written into the original source: each text run of the source is mapped 1:1 to a DOM text node when the email is opened, and only the runs whose text changed are rewritten. Everything else (entities, `<br />`, attribute order, whitespace) keeps its bytes.
   - Any other edit (bold, Enter, an inserted image or button, a paste) is saved as the browser serializes the edited body: the DOM is identical, and markup the HTML parser normalizes is written in its normal form (an implied `<tbody>` appears, `<br />` becomes `<br>`, `&#9656;` becomes `▸`). Word's `<![if !supportLists]>` is restored (the parser reads it as a comment). Uploaded images keep `src="cid:…"` (the display URL is only used in the editor; restored on a copy of the DOM, so a temporary signed URL can never be stored).
   - The I-88 sanitizer (`sanitize_email_html`) stays the only cleaner, on save as today.
   - **Blank lines around the body are trimmed when an edited body is saved** (I-103, 2026-12-24; `trimBlankEdges` in `clean-html.ts`): leading and trailing empty `<p>`/`<div>`, `<p><br></p>`, `&nbsp;`-only blocks and lone `<br>`, at the top level of the body. Blank lines between content are never touched (I-83), nor is an empty block that may be drawn (a height, background, border or padding, or a class/id when the email has a `<style>` block), nor a body that is nothing but blank lines. A save without a body edit stores the body as it was; existing steps are not migrated.
3. **One editor, no modes.** Code view (`</>`) shows the stored string itself; switching back loads it, so code → visual → code is identical. No Visual/HTML switch, no "Edit text" panel, no switch warnings. The I-99 "invisible link" and "large email" notices and the Google-hosted image warning stay.
4. **Saving a step** stores the body and sets `email_editor_mode = 'HTML'`, so it is sent exactly as edited, with no send-time rewriting. Only when the body changed: a save that changes only the subject, pre-header or CC/BCC keeps the step's mode. A step that was `VISUAL` gets everything VISUAL bodies got at send time written into its body on that save (`visualBodyAsHtml` in `clean-html.ts`), so it keeps sending exactly as before. The send-time transforms were checked (2026-12-24): the only VISUAL-only one is the I-99 block-image styles (`style_block_images` in `render_step_content`, ported and tested against the Python cases); the I-83 blank-line `<br>` (`render_template_content`) and the pre-header, sanitizer and footer apply to every mode, and the blank-line `<br>` is written in too so the stored body is what is sent. `tests/fixtures/email-editor/visual-to-html/` holds a VISUAL body and its saved form: the frontend test checks the conversion, `backend/tests/test_visual_saved_as_html.py` that both send byte-identically (body and content digest). Existing steps open as stored and keep their mode until someone edits and saves them. No migration, no data rewrite.
5. **Toolbar** (below the body, Instantly-style; Outly's icons and names): Text (font, size, colour, bold/italic/underline, alignment, lists, clear formatting), Variables (lead and custom fields; `{{firstName}}`-style tags are mapped on paste as before), Link, Image (the I-99 upload and server shrinking; inserted as its own block with the block styles at insert time, icons under 100 px in line; at its natural width, at most 600 px, or 200 px when the file name contains "logo"; a selected image is resized with the corner handle, a preset or a typed width, 24–600 px, always written to the `width` attribute with `height:auto` and `max-width:100%`, replacing any other size on the image (I-107)), Button (the I-99 bulletproof button, `buttonMarkup`), Emoji (a local list, no network), Unsubscribe link, Attachments, Clean HTML, `</>` code view, Desktop/Mobile canvas width, Preview (opens the existing preview and Send test email panel).
   - Formatting uses `document.execCommand`, which every browser still supports and which keeps the browser's own undo/redo. It is deprecated without a replacement; the risk is accepted because Gmail-style editors depend on it, and the alternative is writing undo, selection and IME handling ourselves.
   - Paste and inserts: clipboard HTML is taken from `<!--StartFragment-->` (as before) and merge tags are mapped. Pasted into an empty body, the clipboard HTML becomes the whole body as it is (so a full document with `<style>` keeps it). Everything else inserted as HTML (a paste into existing text, a button, an image, a link, the unsubscribe link) goes into the DOM directly, exactly as given. Not `insertHTML`: measured in Chromium, it rewrites the inserted inline styles (it dropped the button's `font-family` and `background-color` and turned hex colours into `rgb()`), and drops `<style>`. The browser's undo does not know about direct inserts, so Ctrl+Z right after one (nothing typed since) restores the body as it was before it; after typing, Ctrl+Z is the browser's own again.
   - An insert into an empty body replaces its placeholder `<p>`. A block inserted on an empty line takes that line's place, and replacing selected lines leaves no empty `<p>` behind (I-103: pasting over a selection left `<p></p>` on both sides of the paste).
   - **Same spacing as the preview** (I-103): the editor and the preview use one base stylesheet (`emailBaseCss` in `html-document.ts`), and none for a full email document. The editor's own CSS adds no spacing except one line of height for an empty `<p>`, which the preview and the sent email show as a blank line (I-83). An empty `<div>` has no height in either. `e2e/document-editor.spec.ts` measures both.
   - The first line typed into an empty body gets a `<p>` like every following one, so a new email is `<p>…</p><p><br></p><p>…</p>` (I-83).
   - Measured in the real app (Playwright, Chromium, `e2e/document-editor.spec.ts`): typing in a 50 KB email, keydown to next frame, median 3.3 ms, p95 5.1 ms, max 23.5 ms (40 keys).
   - **Clean HTML** (Gmail-like tidy-up): removes `id`, `class` (kept when the email has a `<style>` block, which may use them), `data-*` (except Outly's), `dir="ltr"`, ordinary comments (never conditional ones), Word's `<o:p>`, empty inline elements and attribute-less `<span>`/`<font>` wrappers. Colours, sizes, fonts, links, images, tables and the document wrapper are kept. It shows the before/after rendering and sizes first and can be undone once applied.
6. **Unsubscribe placeholder `{{unsubscribe_link}}`** (body only; inserted as `<a href="{{unsubscribe_link}}">Unsubscribe</a>`):
   - It is not a lead variable: rendering keeps it as written, and the send path (`compose_campaign_body`, shared with preview and test send) replaces it with the message's signed link. The sanitizer accepts exactly this placeholder as a link (other `{{…}}` URLs stay refused, ADR-0025).
   - When the rendered body contains it (outside `<style>`), the automatic footer's text and link are not added again; the workspace's postal address, when set, is still added. The `List-Unsubscribe` and `List-Unsubscribe-Post` headers are always sent.
   - Preflight warns (does not block) when a step has the placeholder but no visible link to it: only inside a comment (Outlook-only), not as an `href`, or inside an element hidden by its inline style. Those readers would get neither the footer nor a link. Hiding through a `<style>` class is not detected.
7. **Flag.** `NEXT_PUBLIC_NEW_EMAIL_EDITOR=true` (build-time, frontend) turns the editor on, **in Chromium browsers only** (Chrome, Edge, Brave, Opera; `isChromiumBrowser` in `lib/feature-flags.ts`: User-Agent Client Hints brand "Chromium", else `Chrome/` in the user agent, iOS browsers excluded since they are WebKit). Firefox and Safari keep the existing editor, without a message, until I-101: in Firefox the body opened first takes no typing (keys arrive, nothing is inserted, until editing is switched off and on after a focus); in WebKit clearing a body and typing again saves nothing. A user agent is a hint, not a guarantee; a spoofed one gets an editor its browser may not handle, with nothing worse than with the old editor at stake for the data (nothing is saved unless Save is clicked). Where on, it is used wherever a body is edited (the sequence step dialog; templates are saved from it and have no editor of their own). No backend flag: the placeholder support is inert until a body contains it.

## Engine comparison (2026-12-23)

Headless Chromium 1243 (Playwright), each fixture loaded, saved unedited, put through code view and back, and edited (one word that occurs once replaced). "Identical" is byte equality with the fixture; "same DOM" is equality after parsing both. Fixtures: the five of I-88 (`tests/fixtures/email-html`) and four modelled on production (`tests/fixtures/email-editor`: the Stancor two-column ▸ table with Gmail fonts and a hosted signature image; the Alan Scott banners, product grid, white "Watch … in Action ▶" link and signature table; a plain Gmail email with signature; an Instantly export with `{{firstName}}`), plus a synthetic 50 KB email (Stancor + Alan Scott repeated).

Contenteditable (b): **every fixture identical unedited, identical after code → visual → code, and the one-word edit changed only that word** (byte-exact). After a structural edit (a bold word added) no fixture lost a table, cell, `<style>` block, comment, Word downlevel conditional, image, link, `style` or `class` attribute or `<font>`, and the document wrapper was byte-identical. The same checks run in jsdom in `html-document.test.ts`.

Jodit (default settings / tuned: iframe, `editHTMLDocumentMode`, `beautifyHTML` and clean-up off), as identical unedited / same DOM / one-word edit exact / lost:

| Fixture | Bytes | Jodit default | Jodit tuned |
|---|---|---|---|
| gmail-signature | 956 | no / no / no / – | no / no / no / – |
| hand-written | 913 | yes / yes / yes / – | no / no / no / – |
| instantly-paste | 1101 | yes / yes / yes / – | no / no / no / – |
| mailchimp-responsive | 3640 | no / no / no / a `style` attribute, text | no / no / no / – |
| outlook-word | 2804 | no / no / no / 4 of 5 Word conditionals, a `style` attribute, text | no / no / no / 4 of 5 Word conditionals |
| alan-scott-banners | 1277 | no / yes / no / – | no / no / no / – |
| gmail-plain-signature | 603 | no / no / no / – | no / no / no / – |
| instantly-export | 647 | no / no / no / – | no / no / no / – |
| stancor-two-column | 2509 | no / no / no / – | no / no / no / – |
| 50 KB synthetic | 53004 | no / no / yes / – | no / no / yes / – |

Jodit adds `rel="noopener noreferrer"` to links, rewrites entities and `<br />`, and in tuned mode wraps the value in its own document (`<title>Jodit Editor</title>` and its CSS end up in the saved HTML). It would also add about 1 MB of script.

Typing on the 50 KB email (Chromium, 54 keystrokes, key down to next frame painted): contenteditable median 10 ms, p95 20 ms, max 21 ms; Jodit default 18 / 67 / 98 ms; Jodit tuned 27 / 37 / 44 ms. Saving (serializing) the 50 KB body: 3 ms unedited or text-only, 7 ms after a structural edit; it runs 250 ms after typing stops and when the editor loses focus, never per keystroke.

## Alternatives considered

- **Jodit** (option a): fails the lossless bar on 8 of 10 inputs (above). Not chosen; no dependency added.
- **Keep Tiptap and add more schema**: the cause of the problem (ADR-0025, I-98): anything outside the schema is lost or needs another mode.
- **A shadow root instead of an iframe**: selection APIs inside shadow roots differ between browsers, and the email's `<head>` and `<body>` attributes have nowhere to live.
- **Write our own undo/selection on top of contenteditable**: much more code for the same result; `execCommand` gives native undo.

## Consequences

- With the flag on, edited steps become `HTML` steps; their body holds what is sent. Rolling the flag back leaves them in HTML mode in the old editor, which shows them as source (ADR-0025), with their layout intact.
- A structural edit normalizes the body once (implied `<tbody>` and so on). The rendering is the same; a byte diff of such a save shows those changes.
- The VML fallback of an inserted button is written from the options at insert time. Editing the button's text in the body later does not update the Outlook fallback; delete and insert the button again.
- `execCommand` is deprecated. If a browser removes it, formatting buttons stop working (typing, paste and code view do not depend on it).
