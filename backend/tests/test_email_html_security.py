"""I-88 security review (fix(I-88-sec), fix(I-88-sec2)): sanitizer bypasses,
the unsubscribe footer in the sent email (incl. Outlook conditional comments
and body clipping), and quadratic regexes on the save/preview/send path."""

# ruff: noqa: E501
from __future__ import annotations

import time
from pathlib import Path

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
FIXTURES = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "email-html"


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
    "unclosed css comments (attr)": '<p style="' + "/* " * 66_000 + '">x</p>',
    "unclosed css comments (block)": "<style>" + "/* " * 66_000 + "</style>",
    "body rule braces": "<style>" + "body{" * 39_000 + "</style>",
    "conditional comments": '<!--[if mso]><div style="display:none"><![endif]-->' * 3_500,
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


# --- fix(I-88-sec2): Outlook conditional comments ------------------------------


@pytest.mark.parametrize(
    ("payload", "clean"),
    [
        ('<!--[if mso]><div style="display:none"><![endif]-->', "<!--[if mso]><div><![endif]-->"),
        ('<!--[if mso]><div style="DISPLAY : None !important;color:red"><![endif]-->', '<!--[if mso]><div style="color:red"><![endif]-->'),
        ('<!--[if mso]><div style="displ\\61y:none"><![endif]-->', "<!--[if mso]><div><![endif]-->"),
        ('<!--[if mso]><td style="visibility:hidden;mso-hide:all"><![endif]-->', "<!--[if mso]><td><![endif]-->"),
        ('<!--[if mso]><div style="max-height:0;height:0px;font-size:0;opacity:0.0;width:10px"><![endif]-->', '<!--[if mso]><div style="width:10px"><![endif]-->'),
        ("<!--[if mso]><div hidden><![endif]-->", "<!--[if mso]><div><![endif]-->"),
        ("<!--[if mso]><style><![endif]-->", "<!--[if mso]><style></style><![endif]-->"),
        ("<!--[if mso]><foo>x</foo><![endif]-->", "<!--[if mso]>x<![endif]-->"),
    ],
)
def test_conditional_comment_content_is_sanitized_and_cannot_hide(payload: str, clean: str) -> None:
    assert sanitize_email_html(payload) == clean
    assert sanitize_email_html(clean) == clean


def test_footer_hiding_inside_conditional_comment_is_neutralised() -> None:
    html, _ = _sent('<p>Hi</p><!--[if mso]><div style="display:none"><![endif]-->')
    # What Outlook sees: the comment's content revealed in place.
    outlook = html.replace("<!--[if mso]>", "").replace("<![endif]-->", "")
    assert UNSUB in html_to_text(outlook)


@pytest.mark.parametrize(
    "ghost",
    [
        '<!--[if mso]><table role="presentation" width="600" align="center"><tr><td><![endif]-->',
        "<!--[if mso]></td></tr></table><![endif]-->",
        "<!--[if mso]><xml><o:OfficeDocumentSettings><o:PixelsPerInch>96</o:PixelsPerInch></o:OfficeDocumentSettings></xml><![endif]-->",
        '<!--[if mso]><v:roundrect href="https://example.com" style="height:44px;width:200px;" fillcolor="#e85d04"><w:anchorlock/><center>Go</center></v:roundrect><![endif]-->',
        "<!--[if !mso]><!--><p>x</p><!--<![endif]-->",
    ],
)
def test_outlook_ghost_patterns_survive_unchanged(ghost: str) -> None:
    clean, removed = sanitize_email_html_report(ghost)
    assert clean == ghost
    assert removed == []


@pytest.mark.parametrize("name", ["outlook-word.html", "mailchimp-responsive.html"])
def test_office_fixtures_stay_byte_identical(name: str) -> None:
    source = (FIXTURES / name).read_text(encoding="utf-8")
    assert sanitize_email_html(source) == source.replace("&pound;", "\u00a3")


# --- fix(I-88-sec2): body clipping ---------------------------------------------


@pytest.mark.parametrize(
    ("payload", "clean"),
    [
        ("<style>body{max-height:40px;overflow:hidden}</style>", "<style>body{}</style>"),
        ("<style>html,body{height:100%;max-height:40px;overflow:hidden;margin:0}</style>", "<style>html,body{margin:0}</style>"),
        ("<style>body > *{position:absolute;transform:scale(0);color:red}</style>", "<style>body > *{color:red}</style>"),
        (":root{clip-path:inset(50%);clip:rect(0,0,0,0);color:red}", ":root{color:red}"),
        ("@media (max-width:600px){body{overflow-y:hidden;overflow-x:hidden;-webkit-transform:none;padding:0}}", "@media (max-width:600px){body{padding:0}}"),
        ('body[title="{"]{max-height:10px}', 'body[title="{"]{}'),
        ("b\\6f dy{max-height:10px}", "b\\6f dy{}"),
        ('body{content:"a;position:fixed";max-height:1px}', 'body{content:"a;position:fixed"}'),
        # Not the body: kept.
        ("#bodyTable{height:100%} .body{overflow:hidden} td{position:relative}", "#bodyTable{height:100%} .body{overflow:hidden} td{position:relative}"),
    ],
)
def test_style_rules_aimed_at_the_root_lose_clipping(payload: str, clean: str) -> None:
    wrap = (lambda css: css) if payload.startswith("<style>") else (lambda css: f"<style>{css}</style>")
    assert sanitize_email_html(wrap(payload)) == wrap(clean)


def test_inline_clipping_on_html_and_body_is_removed() -> None:
    clean, removed = sanitize_email_html_report(
        '<html style="height:10px;position:fixed;color:red"><body style="max-height:40px;overflow:hidden;margin:0"><p>x</p></body></html>'
    )
    assert clean == '<html style="color:red"><body style="margin:0"><p>x</p></body></html>'
    assert removed == ["2 body clipping styles"]
    # Elsewhere they are ordinary layout and stay.
    div = '<div style="height:40px;overflow:hidden;position:relative">x</div>'
    assert sanitize_email_html(div) == div


def test_body_clipping_payload_no_longer_clips_the_sent_footer() -> None:
    html, _ = _sent("<style>body{max-height:40px;overflow:hidden}</style><p>Hi</p>")
    assert html.startswith("<style>body{}</style><p>Hi</p>")
    assert UNSUB in html
