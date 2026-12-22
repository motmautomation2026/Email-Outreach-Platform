"""I-88 / ADR-0025: real-world email HTML is kept, previewed and sent exactly,
apart from unsafe content. Built around tests/fixtures/email-html (anonymised)."""

# The injection matrix reads best one payload per line.
# ruff: noqa: E501
from __future__ import annotations

import re
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.modules.campaigns.message_rendering import render_step_content
from app.modules.templates.rendering import DEFAULT_SAMPLE_DATA
from app.modules.templates.sanitizer import (
    sanitize_email_html,
    sanitize_email_html_report,
)
from app.modules.templates.variables import validate_template_content
from app.modules.unsubscribe.compliance import (
    ComplianceInfo,
    compose_campaign_body,
    html_to_text,
)

FIXTURES = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "email-html"
NAMES = sorted(p.name for p in FIXTURES.glob("*.html"))
PIXEL = "https://t.example.com/api/v1/t/o/TOKEN.gif"
UNSUB = "https://u.example.com/api/v1/unsubscribe/TOKEN"


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _mapped(name: str) -> str:
    """The fixture after the editor's paste mapping of Instantly-style tags
    (frontend mapMergeTags); unmapped they are refused as unknown variables."""
    return (
        _fixture(name)
        .replace("{{companyName}}", "{{company}}")
        .replace("{{firstName|there}}", "{{first_name|there}}")
    )


def _count(html: str, pattern: str) -> int:
    return len(re.findall(pattern, html, re.IGNORECASE))


def _structure(html: str) -> dict[str, int]:
    return {
        "table": _count(html, r"<table\b"),
        "tr": _count(html, r"<tr\b"),
        "td": _count(html, r"<t[dh]\b"),
        "style_blocks": _count(html, r"<style\b"),
        "style_attrs": _count(html, r"\sstyle="),
        "class_attrs": _count(html, r"\sclass="),
        "comments": _count(html, r"<!--"),
        "img": _count(html, r"<img\b"),
        "a": _count(html, r"<a\b"),
    }


def _send(body_html: str, preheader: str | None = None) -> tuple[str, str]:
    """What the send path produces for one lead: the frozen render, then the
    footer and pixel step of SendingService._compose_outbound."""
    rendered = render_step_content(
        subject="s",
        body_html=sanitize_email_html(body_html),
        frozen_variables={"first_name": "Ada", "company": "Acme"},
        renderer_version=1,
        preheader=preheader,
    )
    return compose_campaign_body(
        rendered.body_html,
        unsubscribe_link=UNSUB,
        info=ComplianceInfo(),
        pixel_url=PIXEL,
    )


def test_fixtures_folder_has_the_five_real_world_emails() -> None:
    assert NAMES == [
        "gmail-signature.html",
        "hand-written.html",
        "instantly-paste.html",
        "mailchimp-responsive.html",
        "outlook-word.html",
    ]


@pytest.mark.parametrize("name", NAMES)
class TestFixtures:
    def test_round_trip_has_no_drift(self, name: str) -> None:
        source = _fixture(name)
        saved, removed = sanitize_email_html_report(source)
        # paste -> save -> load -> save stores identical HTML.
        assert sanitize_email_html(saved) == saved
        assert removed == []
        assert _structure(saved) == _structure(source)

    def test_kept_byte_for_byte_apart_from_entity_spelling(self, name: str) -> None:
        source = _fixture(name)
        # Word writes &pound;; the stored copy has the character itself.
        assert sanitize_email_html(source) == source.replace("&pound;", "£")

    def test_send_render_keeps_structure_and_adds_each_extra_once(
        self, name: str
    ) -> None:
        source = _fixture(name)
        html, _ = _send(source, preheader="Quick question")
        assert _structure(html)["table"] == _structure(source)["table"]
        assert _structure(html)["td"] == _structure(source)["td"]
        assert _structure(html)["style_blocks"] == _structure(source)["style_blocks"]
        assert _structure(html)["class_attrs"] == _structure(source)["class_attrs"]
        assert html.count(PIXEL) == 1
        assert html.count(UNSUB) == 1
        assert html.count("Quick question") == 1
        assert _count(html, r"<html\b") == _count(source, r"<html\b") <= 1
        assert _count(html, r"<body\b") == _count(source, r"<body\b")

    def test_full_documents_keep_extras_inside_body(self, name: str) -> None:
        source = _fixture(name)
        html, _ = _send(source, preheader="Quick question")
        if "</body>" not in source:
            assert html.rstrip().endswith("/>")  # pixel last, after the footer
            return
        body_start = re.search(r"<body\b[^>]*>", html)
        assert body_start is not None
        body_end = html.rindex("</body>")
        for marker in ("Quick question", UNSUB, PIXEL):
            assert body_start.end() <= html.index(marker) < body_end
        assert html.rstrip().endswith("</html>")

    def test_plain_text_is_readable(self, name: str) -> None:
        _, text = _send(_fixture(name), preheader="Quick question")
        assert "{" not in text and "<" not in text  # no CSS, no markup
        assert "Quick question" not in text  # hidden pre-header excluded
        assert "mso" not in text.lower()
        assert "\n\n\n\n\n" not in text
        assert text.rstrip().endswith(f"Unsubscribe: {UNSUB}")


def test_plain_text_tables_and_links() -> None:
    _, instantly = _send(_fixture("instantly-paste.html"))
    assert "▸ Laser cutting up to 25 mm, shipped in 5 days" in instantly
    assert "northwind.example.com" in instantly
    _, hand = _send(_fixture("hand-written.html"))
    assert "Backend 16 days" in hand
    assert "Read the case study (https://example.com/case-study)" in hand
    _, mailchimp = _send(_fixture("mailchimp-responsive.html"))
    assert "Three new services" not in mailchimp  # display:none preheader span
    assert "Hi Ada," in mailchimp
    assert "Book a call (https://example.com/book)" in mailchimp
    _, word = _send(_fixture("outlook-word.html"))
    # Word wraps each cell in a <p>, so its cells are separate short lines.
    assert "Standard\n\n£120 / month" in word
    assert "Font Definitions" not in word


def test_mailchimp_media_query_braces_are_not_placeholders() -> None:
    body = sanitize_email_html(_fixture("mailchimp-responsive.html"))
    assert "!important; }}" in body
    schema = validate_template_content("Hi", body)
    assert schema["standard"] == ["company", "first_name"]


def test_variables_inside_style_are_neither_rendered_nor_validated() -> None:
    body = "<style>.a{content:'{{first_name}}'}</style><p>{{first_name}}</p>"
    validate_template_content("s", body)
    html, _ = _send(body)
    assert "<style>.a{content:'{{first_name}}'}</style><p>Ada</p>" in html


# --- the safety sanitizer: injections inside layout HTML ----------------------


@pytest.mark.parametrize(
    "injected,forbidden,report",
    [
        ("<td><script>alert(1)</script>x</td>", "alert", "1 script"),
        ('<td><img src="x.png" onerror="alert(1)"></td>', "onerror", "1 onerror attribute"),
        ('<td><a href="javascript:alert(1)">x</a></td>', "javascript", "1 unsafe link"),
        ('<td><a href=" JaVa\tScRiPt:alert(1)">x</a></td>', "alert", "1 unsafe link"),
        ('<td background="javascript:alert(1)">x</td>', "javascript", "1 unsafe link"),
        ('<td style="background:url(javascript:alert(1))">x</td>', "javascript", "1 unsafe style"),
        ('<td style="width:expression(alert(1))">x</td>', "expression", "1 unsafe style"),
        ('<td style="width:e\\78 pression(alert(1))">x</td>', "pression", "1 unsafe style"),
        ("<style>td{background:url(javascript:alert(1))}</style>", "javascript", "1 unsafe style"),
        ("<style>@import url(https://evil.example/x.css);</style>", "@import", "1 unsafe style"),
        ("<style>td{behavior:url(x.htc)}</style>", "behavior", "1 unsafe style"),
        ("<style>a{}</style ><script>alert(1)</script>", "alert", "1 script"),
        ('<td><iframe src="https://evil.example"></iframe>x</td>', "iframe", "1 <iframe> element"),
        ('<td><form action="https://evil.example"><input name="p"></form>x</td>', "form", "1 <form> element"),
        ('<meta http-equiv="refresh" content="0;url=https://evil.example">', "refresh", "1 meta refresh"),
        ('<base href="https://evil.example/">', "base", "1 <base> element"),
        ("<!--[if mso]><script>alert(1)</script><![endif]-->", "alert", "1 comment with active content"),
        ("<!-- --!><img src=x onerror=alert(1)> -->", "onerror", "1 comment with active content"),
        ('<td><img src="data:image/svg+xml;base64,AAAA"></td>', "data:", "1 unsafe link"),
        ("<td><svg><script>alert(1)</script></svg>x</td>", "alert", "1 <svg> element"),
        ('<td><a href="{{website}}">x</a></td>', "{{website}}", "1 unsafe link"),
    ],
)
def test_sanitizer_removes_injections_inside_layout(
    injected: str, forbidden: str, report: str
) -> None:
    source = _fixture("mailchimp-responsive.html").replace(
        "<center>", f"<center><table><tr>{injected}</tr></table>", 1
    )
    clean, removed = sanitize_email_html_report(source)
    assert forbidden not in clean
    assert report in removed
    # Everything else is untouched.
    assert "@media only screen" in clean and "<!--[if mso]><v:roundrect" in clean
    assert sanitize_email_html(clean) == clean


def test_removal_report_counts_and_pluralises() -> None:
    _, removed = sanitize_email_html_report(
        '<p onclick="a()">x</p><p onclick="b()">y</p><script>1</script>'
    )
    assert removed == ["2 onclick attributes", "1 script"]


def test_conditional_comments_and_vml_are_kept() -> None:
    body = sanitize_email_html(_fixture("mailchimp-responsive.html"))
    assert "<!--[if mso]><v:roundrect" in body
    assert "<!--[if !mso]><!-->" in body and "<!--<![endif]-->" in body
    word = sanitize_email_html(_fixture("outlook-word.html"))
    assert "<![if !supportLists]>" in word and "<![endif]>" in word
    assert "<o:p></o:p>" in word


# --- preview equals send ------------------------------------------------------


def _preview(body: str, *, tracking: bool) -> Any:
    from app.api.deps import WorkspaceContext
    from app.modules.templates import service as template_service
    from app.schemas.templates import TemplatePreviewIn

    class _Campaigns:
        def get_workspace_defaults(self, **_: Any) -> dict[str, Any]:
            return {"compliance": {"postal_address": "1 Sample Street"}}

    settings = SimpleNamespace(
        open_tracking_enabled=tracking,
        tracking_signing_key="k" if tracking else "",
        tracking_base_url="https://t.example.com" if tracking else "",
    )
    service = template_service.TemplateService.__new__(template_service.TemplateService)
    service.campaigns_repo = _Campaigns()  # type: ignore[assignment]
    original = template_service.get_settings
    template_service.get_settings = lambda: settings  # type: ignore[assignment]
    try:
        return service.preview_template(
            WorkspaceContext(
                workspace_id=uuid.uuid4(), user_id=uuid.uuid4(), role_code="MEMBER"
            ),
            TemplatePreviewIn(subject="Hi", body_html=body, preheader="Pre"),
        )
    finally:
        template_service.get_settings = original  # type: ignore[assignment]


@pytest.mark.parametrize("name", NAMES)
def test_preview_is_the_send_composition(name: str) -> None:
    result = _preview(_mapped(name), tracking=True)
    rendered = render_step_content(
        subject="Hi",
        body_html=sanitize_email_html(_mapped(name)),
        frozen_variables=DEFAULT_SAMPLE_DATA,
        renderer_version=1,
        preheader="Pre",
    )
    html, text = compose_campaign_body(
        rendered.body_html,
        unsubscribe_link="#",
        info=ComplianceInfo(postal_address="1 Sample Street"),
        pixel_url="https://t.example.com/api/v1/t/o/preview.gif",
    )
    assert result.body_html == html
    assert result.text_body == text
    assert result.removed_content == []
    assert "1 Sample Street" in result.body_html


def test_unmapped_instantly_tag_is_still_refused_as_unknown() -> None:
    from app.core.errors import AppError

    with pytest.raises(AppError, match="companyName"):
        _preview(_fixture("instantly-paste.html"), tracking=False)


def test_preview_without_tracking_has_no_pixel_and_reports_removals() -> None:
    result = _preview('<p onclick="x()">Hi</p><script>s()</script>', tracking=False)
    assert "/t/o/" not in result.body_html
    assert "Unsubscribe</a>" in result.body_html
    assert result.removed_content == ["1 onclick attribute", "1 script"]


# --- the editing mode is stored with the step ---------------------------------


def test_editor_mode_values() -> None:
    from pydantic import ValidationError

    from app.modules.campaigns.schemas import (
        SequenceStepCreateIn,
        SequenceStepUpdateIn,
    )

    assert SequenceStepCreateIn(kind="EMAIL", position=1).email_editor_mode == "VISUAL"
    assert SequenceStepUpdateIn(expected_version=1).email_editor_mode is None
    assert (
        SequenceStepUpdateIn(expected_version=1, email_editor_mode="HTML").email_editor_mode
        == "HTML"
    )
    with pytest.raises(ValidationError):
        SequenceStepUpdateIn(expected_version=1, email_editor_mode="SOURCE")


def test_i83_blank_lines_still_hold_for_visual_editor_output() -> None:
    html, text = _send("<p>A</p><p></p><p></p><p>B</p>")
    assert html.startswith("<p>A</p><p><br></p><p><br></p><p>B</p>")
    assert text.startswith("A\n\n\n\nB")


def test_html_to_text_skips_nested_hidden_elements() -> None:
    text = html_to_text(
        '<div style="display: none"><div>hidden</div><p>also</p></div><p>shown</p>'
    )
    assert text == "shown"
