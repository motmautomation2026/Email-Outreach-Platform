# Lossless email HTML: HTML editing mode, one safety sanitizer, preview equals send

## Status

Accepted — 2026-12-22 (I-88, owner's design). Supersedes decision 3 of [ADR-0017](0017-branded-email-layout-and-sanitizer-profile.md) (the scoped `branded` sanitizer profile). Migration `0055_step_editor_mode.sql` is prepared and **not applied**.

## Context

Production campaign "21/12/26 Stancor", step 1, was pasted from Instantly. The visual editor (Tiptap) re-parsed the paste into its own schema: table rows became separate paragraphs ("▸" in one `<p>`, the text in the next), and the editor only said "Some HTML isn't supported by the visual editor and was simplified". The server then ran an allow-list sanitizer that also strips `<style>`, classes, widths, `bgcolor`, `cellpadding`, `<div>` attributes and every comment, so even HTML typed in source mode could not be kept. Real email HTML (Instantly, Gmail signatures, Outlook/Word, Mailchimp-style templates) depends on all of that.

The preview and the send also differed: the preview ran a different (deny-list) sanitizer and had no unsubscribe footer or open pixel, and the hidden pre-header and the footer were added before `<html>` / after `</html>` when a full document was stored.

## Decision

1. **Two editing modes per email step**, stored in `sequence_steps.email_editor_mode` (`VISUAL` default, or `HTML`). VISUAL is the existing rich editor. HTML is a code editor (syntax highlighting, no new dependency) next to the existing live preview; the body is stored exactly as sent through the safety sanitizer, and the visual editor never touches it. The mode does not change what is sent, so it is not part of the frozen sequence digest.
2. **No silent loss.**
   - *Paste* into the visual editor: the clipboard HTML is run through the editor schema in memory and compared. If structure would be lost (tables, styled divs, `<style>`, classes, widths, heights, background colours, conditional comments, images), the original HTML is kept and the step switches to HTML mode with the note "This email uses advanced layout, so it's kept in HTML mode to preserve it exactly." Clipboard trivia (margins, `dir`, Google Docs ids, bare `<div>` wrappers) is not counted, otherwise every paste from Gmail or Docs would leave the visual editor.
   - *Template import* and *opening a stored step* use the strict round-trip check: anything the visual editor would change opens in HTML mode.
   - *HTML → VISUAL* is allowed only after a confirmation that lists what would be lost. The old "was simplified" warning is removed.
3. **One safety sanitizer** (`sanitize_email_html`) for save, preview, test send and therefore send. It keeps full email layout HTML and strips only: `script`, `iframe`, `object`, `embed`, `applet`, `form`/`input`/`button`/`select`/`textarea`, `svg`/`math`/`template`/`noscript`/`frame(set)`, `base`, `meta http-equiv=refresh`, `on*` attributes, URLs with a scheme other than `http`, `https`, `mailto`, `tel` or `cid` (so `javascript:`, `vbscript:` and `data:` are removed; `data:image` is not allowed today and stays disallowed), a URL attribute starting with `{{` (a lead value could supply the scheme), CSS declarations containing `expression(`, `javascript:`, `vbscript:`, `behavior:`, `-moz-binding`, `@import` or a `url()` with a disallowed scheme (CSS escapes and comments are decoded before the check), and comments that contain active content. Conditional comments (`<!--[if mso]>…<![endif]-->`, `<![if …]>`), `<!DOCTYPE>`, `html/head/body`, `<style>`, `<title>`, other `<meta>`, `<link>` with a safe URL, tables with all presentational attributes, `class`, `id`, `style` and `<o:p>` are kept. Unknown tags are removed but their text is kept. The sanitizer reports what it removed ("1 script, 2 onclick attributes"); the preview returns that report so the editor shows it before saving. Its output is a fixed point (sanitizing twice changes nothing), so paste → save → load → save never drifts.
4. **Preview equals send.** The preview endpoint sanitizes with the same function, renders with `render_step_content` (variables, I-83 blank lines, pre-header) and adds the footer and pixel with the same function the send path uses (`compose_campaign_body`), with placeholder links because the real ones are signed per message. The pre-header goes right after `<body>` and the footer and pixel right before `</body>` when the HTML is a full document. The preview iframe stays sandboxed without scripts. There is **no click tracking** in the product (an ADR-0017 gap), so no link rewriting is added here.
5. **Plain-text part** (`html_to_text`): table cells are separated, rows become lines, links become "text (url)", and `<head>`, `<style>`, comments and hidden elements (`display:none`, `mso-hide:all`, which includes the pre-header) are left out.
6. **Merge tags on paste** (both modes, case-insensitive): `{{firstName}}`, `{{first_name}}`, `{first_name}`, `[First Name]`, `%FIRSTNAME%` and the same for last name, company, email, phone and website become `{{first_name}}` etc., keeping fallbacks. Other `{{tags}}` are kept and blocked by the existing unknown-variable check.
7. **Warnings, not blocks:** plain text such as "First Name" after a greeting or alone in brackets ("This looks like a variable typed as text", one-click replace), and images hot-linked from hosts that expire or block hot-linking (`lh3.googleusercontent.com`, Google Photos, Drive), with "Upload to Outly instead" through the existing inline-image upload.
8. **Variables inside `<style>`** are neither validated nor substituted: braces in CSS (`@media{.a{}}`) are not placeholders, and a lead value must never be written into CSS.

## Alternatives considered

- **Keep the branded profile and add a third one**: three policies drift apart and the preview would still differ from the send. One policy is simpler to reason about.
- **Derive the mode from the HTML on every load** (no column): a user who chose HTML for content the visual editor happens to reproduce would be switched back and their HTML rewritten.
- **CodeMirror for the HTML editor**: several new packages for a highlighted textarea; a textarea over a highlighted `<pre>` is enough.
- **Sanitize the inside of conditional comments**: it would remove the VML that Outlook buttons and backgrounds need. Those comments are only read by Outlook's Word engine, which runs no script; comments with script-like content are removed whole.

## Consequences

- The sanitizer now admits far more markup for every campaign type (it used to be scoped to personalized HTML campaigns). Mitigated by the strict list of removed constructs, the sandboxed preview, HTML-escaped variable values, no substitution inside `<style>`, and an injection test matrix (script, `onerror`, `javascript:` inside tables, in `<style>`, in attributes, in comments, CSS escapes).
- Generated per-lead emails (ADR-0012) are still assembled from validated paragraphs; passing them through the wider sanitizer changes nothing for them.
- Existing steps whose stored HTML was already flattened cannot be recovered; the original must be pasted again.
- Code deployed before migration 0055 fails on step saves; apply the migration first.
