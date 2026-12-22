"""I-88 security review (fix(I-88-sec)): sanitizer bypasses, the unsubscribe
footer in the sent email, and quadratic regexes on the save/preview/send path."""

# ruff: noqa: E501
from __future__ import annotations

import time

import pytest

from app.modules.campaigns.message_rendering import render_step_content
from app.modules.templates.sanitizer import (
    sanitize_email_html,
    sanitize_email_html_report,
)
from app.modules.templates.variables import (
    strip_style_blocks,
    validate_template_content,
)
from app.modules.unsubscribe.compliance import (
    ComplianceInfo,
    build_footer_html,
    compose_campaign_body,
    html_to_text,
)

UNSUB = "https://u.example.com/api/v1/unsubscribe/TOKEN"


def _sent(body: str) -> tuple[str, str]:
    rendered = render_step_content(
        subject="s", body_html=sanitize_email_html(body), frozen_variables={}, renderer_version=1
    )
    return compose_campaign_body(rendered.body_html, unsubscribe_link=UNSUB, info=ComplianceInfo())


@pytest.mark.parametrize(
    "payload",
    [
        '<!--><a href="&#106;avascript:alert(1)">x</a>-->',
        '<!---><a href="&#106;avascript:alert(1)">x</a>-->',
        '<p>Hi</p><!--><div style="position:fixed;inset:0">fake</div>-->',
    ],
)
def test_abruptly_closed_comment_cannot_smuggle_markup(payload: str) -> None:
    # Browsers end "<!-->" / "<!--->" at once, so what follows would be live markup.
    clean, removed = sanitize_email_html_report(payload)
    assert "<!--" not in clean
    assert "avascript" not in clean and "position:fixed" not in clean
    assert "1 malformed comment" in removed


def test_body_close_inside_comment_is_removed() -> None:
    clean = sanitize_email_html("<p>Hi</p><!-- </body> -->")
    assert clean == "<p>Hi</p>"
    html, _ = _sent("<p>Hi</p><!-- </body> -->")
    assert html.index("Unsubscribe") > html.index("<p>Hi</p>")
    assert "<!--" not in html


@pytest.mark.parametrize(
    "body",
    [
        "<p>Hi</p><style>",
        "<p>Hi</p><title>",
        '<p>Hi</p><div style="display:none">',
        '<p>Hi</p><a href="https://x.example" style="display:none">',
        '<p>Hi</p><table><tr><td style="display:none">',
        "<head><p>Hi</p>",
        "<p>Hi</p><![if false]>",
    ],
)
def test_unclosed_element_cannot_swallow_the_footer(body: str) -> None:
    html, text = _sent(body)
    # html_to_text drops <style>, <title> and display:none content: what it
    # keeps is what a reader sees.
    assert UNSUB in html_to_text(html)
    assert UNSUB in text
    assert sanitize_email_html(sanitize_email_html(body)) == sanitize_email_html(body)


def test_balanced_markup_gets_no_extra_closers() -> None:
    for body in (
        "<table><tr><td>a<td>b</tr></table>",
        "<ul><li>a<li>b</ul>",
        "<p>a<p>b",
        "<div><span>x</div>",
        "<![if !mso]><p>x</p><![endif]>",
    ):
        assert sanitize_email_html(body) == body


def test_footer_resists_authored_css() -> None:
    footer = build_footer_html(UNSUB, ComplianceInfo())
    div_style = footer.split('style="', 1)[1].split('"', 1)[0]
    link_style = footer.split('<a ', 1)[1].split('style="', 1)[1].split('"', 1)[0]
    for prop in ("visibility:visible", "opacity:1", "font-size:12px", "position:static"):
        assert f"{prop}!important" in div_style
        assert f"{prop}!important" in link_style
    assert "display:block!important" in div_style
    assert "display:inline!important" in link_style
    assert "max-height:none!important" in div_style


QUADRATIC_BODIES = {
    "p in style": "<style>" + "<p " * 66_000 + "</style>",
    "p in comment": "<!-- " + "<p " * 66_000 + " -->",
    "style in comment": "<!-- " + "<style>" * 28_000 + " -->",
    "style no gt in comment": "<!-- " + "<style " * 28_000 + " -->",
    "open spans then stray ends": "<span>" * 10_000 + "</div>" * 10_000,
}


@pytest.mark.parametrize("name", sorted(QUADRATIC_BODIES))
def test_max_size_body_is_processed_in_linear_time(name: str) -> None:
    body = QUADRATIC_BODIES[name]
    assert len(body) <= 200_000
    started = time.perf_counter()
    clean = sanitize_email_html(body)
    validate_template_content("s", clean)
    strip_style_blocks(clean)
    html, _ = _sent(body)
    html_to_text(html)
    # Each took 1-175 s before the fix; linear work is well under a second.
    assert time.perf_counter() - started < 5
