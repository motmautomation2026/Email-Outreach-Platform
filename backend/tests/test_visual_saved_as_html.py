"""I-100: a VISUAL step saved by the document editor becomes an HTML step.

The editor writes into the body what VISUAL steps got at send time (I-99 block
image styles; the I-83 blank-line <br>, which every mode gets anyway), so the
email that goes out does not change. The saved form in the fixture is what the
frontend's visualBodyAsHtml produces (checked by clean-html.test.ts against
the same file)."""

from __future__ import annotations

from pathlib import Path

from app.modules.campaigns.message_rendering import render_step_content
from app.modules.templates.sanitizer import sanitize_email_html

_REPO = Path(__file__).resolve().parents[2]
_FIXTURES = _REPO / "tests" / "fixtures" / "email-editor" / "visual-to-html"
VISUAL = (_FIXTURES / "visual.html").read_text(encoding="utf-8")
SAVED = (_FIXTURES / "saved-as-html.html").read_text(encoding="utf-8")


def _render(body: str, mode: str) -> tuple[str, str]:
    rendered = render_step_content(
        subject="Hi {{first_name}}",
        body_html=body,
        frozen_variables={"first_name": "Ada"},
        renderer_version=1,
        preheader="A quick note",
        editor_mode=mode,
    )
    return rendered.body_html, rendered.content_digest


def test_saved_as_html_sends_exactly_what_the_visual_step_sent() -> None:
    assert SAVED != VISUAL  # the fixture really exercises both rules
    assert _render(SAVED, "HTML") == _render(VISUAL, "VISUAL")


def test_the_saved_body_passes_the_sanitizer_unchanged() -> None:
    # The step save sanitizes the body; neither form may be altered by it.
    assert sanitize_email_html(VISUAL) == VISUAL
    assert sanitize_email_html(SAVED) == SAVED


def test_saving_again_changes_nothing() -> None:
    # An HTML step is sent as written, and the saved form is already final.
    assert _render(SAVED, "VISUAL") == _render(SAVED, "HTML")
