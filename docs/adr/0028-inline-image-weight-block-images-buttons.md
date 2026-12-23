# Inline image weight, block images and email buttons

## Status

Accepted — 2026-12-23 (I-99). The owner decided that images are shrunk automatically. No migration. Adds one backend dependency (Pillow).

## Context

Production campaign "21-12-26 Alan Scott", step 1 (visual mode), held `<p><img src="cid:…" width="600"><img src="cid:…" width="600"></p>`. The editor preview stacked the two pictures, but Gmail on a wide screen put them side by side. Its three inline images weighed 2.3 MB of the 2.5 MB step limit (1.1 MB + 1.1 MB + 26 KB): camera-sized files shown at 600 px. Heavy emails are filtered more often. A link, "Watch SureMono in Action ▶", had white text and no background, so it could not be seen.

## Decision

1. **Images as blocks.** The visual editor inserts each uploaded image in its own paragraph. Only an icon (natural width under 100 px) goes in line with the text, at its own width. When a **VISUAL** step is rendered (preview, test send, planning/render worker, reconcile; one function, `render_step_content(editor_mode=…)`), every `<img>` that is at least 200 px wide, or has no width, gets `display:block;max-width:100%;height:auto;border:0`. Declarations already in the image's `style` are kept and never overridden. Bodies in **HTML** mode, and renders with no mode (templates, generated emails), are left exactly as written (ADR-0025). Messages already rendered keep their HTML; sent messages never change.
2. **Preview width.** The preview has a Desktop / Mobile switch (full width / 375 px), so the wide-screen layout can be seen before sending.
3. **Weight.** Inline images are resized to at most 1200 px wide (sharp at 600 px on 2× screens) and re-encoded: JPEG quality 80 when the image is opaque, optimised PNG when it has real transparency. The EXIF orientation is applied, then metadata (EXIF, GPS, ICC) is dropped. The original is kept when the result is not smaller. GIFs are left alone (animation). This happens:
   - on upload (`disposition=INLINE` only; a file attached as a file is sent as uploaded);
   - for existing inline images of 150 KB or more, after the step is next saved (`PATCH …/sequence/steps/{id}`). Each image is replaced under its **same content id**, so the body does not change; delete and insert run in one savepoint, so a lost race keeps the original row. The step's permission rules for attachment changes apply (DRAFT, or PAUSED for `campaigns.execute` on a standard campaign, audited); otherwise nothing happens. It is best-effort: an unreadable, tampered (SHA-256 mismatch) or undecodable file is left as it was, and the save still succeeds.
   - The original object is **not** deleted at once: a request that rolls back after deleting it would leave a row pointing at nothing. It becomes an orphan object, like an abandoned upload; removing orphans is the storage cleanup follow-up of ADR-0010.
   The editor shows the email size (HTML plus every file) and warns above 500 KB: "Large emails are more likely to land in spam". The 2.5 MB limit is unchanged; for inline images only the server checks the total, after resizing.
4. **Buttons.** The visual editor has a Button element (text, link, background colour, text colour, size, corners). It is written as a one-cell table (`bgcolor` and inline styles on the cell and the link) — the bulletproof pattern — with a VML `v:roundrect` for Outlook on Windows in `<!--[if mso]>`, and the table hidden from Outlook with `<!--[if !mso]><!-->…<!--<![endif]-->`. ProseMirror cannot hold comments, so the fallback is generated from the table's `data-*` attributes every time the editor writes HTML; the output is stable through the editor and is a fixed point of the sanitizer (tested), so save → load → save never drifts. Colours, corner radius and size are allow-listed; `< > " '` in the link are percent-encoded so they cannot leave the attribute or the comment.
5. **Invisible links.** On save, a link whose text is white or near-white (every channel ≥ 240) with no background behind it raises "This link may be invisible". The colour is taken only from the link and its contents (mail clients colour links themselves); the background from the nearest element that sets one. A warning, not a block.

## Alternatives considered

- **Resize in the browser (canvas) before upload.** No dependency and no server-side decoding, but existing images would need a download/re-upload/body-rewrite/delete sequence of separate requests from the browser, which can half-fail and leave orphan rows that count against the step limits; and it cannot be tested without a real browser. Server-side resizing covers both cases in one place.
- **Add the block styles in the editor's HTML instead of at render.** Existing steps (Alan Scott) would only be fixed after being opened and re-saved, and every opened step would show as changed.
- **Delete the original object at once.** See decision 3.

## Consequences

- **Dependency:** `pillow==12.3.0` (HPND licence, actively maintained, the standard Python imaging library), exact-pinned like the other runtime dependencies (no lock file). It decodes untrusted images in the API process. Mitigations: only PNG/JPEG/WebP that already passed `validate_upload` (≤ 2.5 MiB, signature checked); dimensions are read from the header and anything over 40 MP is not decoded (decompression bombs); any decoder error means "keep the original". Upgrade it deliberately for security releases.
- The API and worker images must be rebuilt (new dependency; the workers select `sequence_steps.email_editor_mode`, so migration 0055 must be applied before they are deployed, as already required for I-88).
- The content digest of VISUAL steps with wide images changes for messages rendered after the deploy (renderer version unchanged, as for I-83); the reconcile pass may re-render queued, unsent messages of a paused campaign accordingly.
- Measured with synthetic images like the Alan Scott ones (`backend/tests/test_email_images.py`): 1,128,444 → 229,208 bytes and 1,128,190 → 229,148 bytes for the two photos, 26,691 → 2,791 bytes for the badge; 2.28 MB → 0.46 MB in total.
