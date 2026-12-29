"""I-100 / ADR-0029 decision 6: the {{unsubscribe_link}} placeholder.

The author places the unsubscribe link; the send composition (shared by send,
preview and test send) fills in the message's signed link and then does not add
the automatic footer link again. List-Unsubscribe headers are always sent."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.core.errors import AppError
from app.modules.campaigns.message_rendering import render_step_content
from app.modules.campaigns.preflight import PreflightService
from app.modules.templates.sanitizer import (
    sanitize_email_html,
    sanitize_email_html_report,
)
from app.modules.templates.variables import (
    parse_and_validate_variables,
    validate_template_content,
)
from app.modules.unsubscribe.compliance import (
    ComplianceInfo,
    compose_campaign_body,
    unsubscribe_headers,
    unsubscribe_link_visible,
)

URL = "https://u.example.com/api/v1/unsubscribe/TOKEN?a=1&b=2"
LINK = '<p>Not interested? <a href="{{unsubscribe_link}}">Unsubscribe</a></p>'
EDITOR_FIXTURES = (
    Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "email-editor"
)


def _render(body: str) -> str:
    return render_step_content(
        subject="Hi",
        body_html=sanitize_email_html(body),
        frozen_variables={"first_name": "Ann"},
        renderer_version=1,
        editor_mode="HTML",
    ).body_html


# --- validation ---------------------------------------------------------------


def test_valid_in_body_and_not_a_lead_variable() -> None:
    names, schema = parse_and_validate_variables(
        f"Hi {{{{first_name}}}} {LINK}", "body"
    )
    assert schema == {"standard": ["first_name"], "custom": []}
    assert "unsubscribe_link" not in names
    validate_template_content("Subject", LINK)


@pytest.mark.parametrize("field", ["subject", "pre-header"])
def test_refused_outside_the_body(field: str) -> None:
    with pytest.raises(AppError, match="only be used in the email body"):
        parse_and_validate_variables("Bye {{unsubscribe_link}}", field)


# --- sanitizer ----------------------------------------------------------------


def test_sanitizer_keeps_the_placeholder_link_and_is_a_fixed_point() -> None:
    saved, removed = sanitize_email_html_report(LINK)
    assert saved == LINK
    assert removed == []
    assert sanitize_email_html(saved) == saved


@pytest.mark.parametrize(
    "href",
    [
        "{{first_name}}",
        "{{unsubscribe_link}}javascript:alert(1)",
        "{{unsubscribe_link|x}}",
    ],
)
def test_sanitizer_still_refuses_other_variable_urls(href: str) -> None:
    saved, removed = sanitize_email_html_report(f'<a href="{href}">x</a>')
    assert saved == "<a>x</a>"
    assert removed == ["1 unsafe link"]


def test_placeholder_is_refused_where_a_client_would_fetch_it() -> None:
    saved, removed = sanitize_email_html_report(
        '<img src="{{unsubscribe_link}}" alt="x">'
    )
    assert saved == '<img alt="x">'
    assert removed == ["1 unsafe link"]


def test_sanitizer_still_removes_scripts_and_handlers() -> None:
    saved = sanitize_email_html(
        f"{LINK}<script>alert(1)</script>"
        '<a href="{{unsubscribe_link}}" onclick="x()">U</a>'
    )
    assert "<script" not in saved and "onclick" not in saved
    assert saved.endswith('<a href="{{unsubscribe_link}}">U</a>')


# --- render keeps it, send fills it ------------------------------------------------


def test_render_keeps_the_placeholder_for_the_send_path() -> None:
    assert _render(LINK) == LINK
    # Written with spaces, it renders in its canonical form.
    assert _render("<p>{{ unsubscribe_link }}</p>") == "<p>{{unsubscribe_link}}</p>"


def test_send_fills_the_link_and_adds_no_footer_link() -> None:
    html, text = compose_campaign_body(
        _render(f"<p>Hi {{{{first_name}}}}</p>{LINK}"),
        unsubscribe_link=URL,
        info=ComplianceInfo(footer_text="Custom footer"),
    )
    escaped = URL.replace("&", "&amp;")
    assert (
        html
        == f'<p>Hi Ann</p><p>Not interested? <a href="{escaped}">Unsubscribe</a></p>'
    )
    assert "Custom footer" not in html and "{{" not in html
    assert text.count(URL) == 1
    assert "Custom footer" not in text


def test_postal_address_is_still_added() -> None:
    html, text = compose_campaign_body(
        LINK,
        unsubscribe_link=URL,
        info=ComplianceInfo(postal_address="1 Main St\nTown"),
    )
    assert html.count("Unsubscribe</a>") == 1
    assert "1 Main St<br>Town" in html
    assert text.endswith("1 Main St\nTown")


def test_without_the_placeholder_the_footer_is_unchanged() -> None:
    html, text = compose_campaign_body(
        "<p>Hi</p>", unsubscribe_link=URL, info=ComplianceInfo()
    )
    assert ">Unsubscribe</a></div>" in html
    assert "Unsubscribe: " + URL in text


def test_placeholder_inside_style_is_not_filled_and_keeps_the_footer() -> None:
    body = "<style>.a{content:'{{unsubscribe_link}}'}</style><p>Hi</p>"
    html, _ = compose_campaign_body(body, unsubscribe_link=URL, info=ComplianceInfo())
    assert "content:'{{unsubscribe_link}}'" in html
    assert ">Unsubscribe</a></div>" in html


def test_headers_do_not_depend_on_the_body() -> None:
    assert unsubscribe_headers(URL) == (
        ("List-Unsubscribe", f"<{URL}>"),
        ("List-Unsubscribe-Post", "List-Unsubscribe=One-Click"),
    )


# --- visible to the reader (preflight) ---------------------------------------------


@pytest.mark.parametrize(
    ("body", "visible"),
    [
        ("<p>Hi</p>", None),
        (LINK, True),
        ("<p>Unsubscribe: {{unsubscribe_link}}</p>", True),
        ('<!--[if mso]><a href="{{unsubscribe_link}}">U</a><![endif]-->', False),
        (
            '<div style="display: none"><p>'
            '<a href="{{unsubscribe_link}}">U</a></p></div>',
            False,
        ),
        ('<a href="{{unsubscribe_link}}" style="mso-hide:all">U</a>', False),
        ('<span style="visibility:hidden">{{unsubscribe_link}}</span>', False),
        ('<div style="display:none">x</div><a href="{{unsubscribe_link}}">U</a>', True),
        ("<style>.a{content:'{{unsubscribe_link}}'}</style>", None),
    ],
)
def test_unsubscribe_link_visible(body: str, visible: bool | None) -> None:
    assert unsubscribe_link_visible(body) is visible


def _step(body: str, position: int = 1) -> Any:
    return SimpleNamespace(
        kind="EMAIL",
        position=position,
        email_same_thread=False,
        email_subject="Hello",
        email_body_html=body,
        email_preheader=None,
        attachments=[],
    )


@pytest.mark.parametrize(
    ("body", "warned"),
    [
        (LINK, False),
        ("<p>Hi</p>", False),
        (
            '<p>Hi</p><!--[if mso]><a href="{{unsubscribe_link}}">U</a><![endif]-->',
            True,
        ),
    ],
)
def test_preflight_warns_when_the_placeholder_is_not_visible(
    body: str, warned: bool
) -> None:
    service = object.__new__(PreflightService)
    service.sequences = SimpleNamespace(
        get_sequence=lambda _c, _id: SimpleNamespace(steps=[_step(body)])
    )
    errors: list[Any] = []
    warnings: list[Any] = []
    service._check_sequence(SimpleNamespace(), "campaign", errors, warnings)
    assert errors == []
    assert [w.code for w in warnings] == (
        ["unsubscribe_link_not_visible"] if warned else []
    )


# --- I-100 fixtures go through the one sanitizer without drift -----------------------


@pytest.mark.parametrize("name", sorted(p.name for p in EDITOR_FIXTURES.glob("*.html")))
def test_editor_fixtures_are_sanitizer_fixed_points_after_one_save(name: str) -> None:
    saved = sanitize_email_html((EDITOR_FIXTURES / name).read_text(encoding="utf-8"))
    assert sanitize_email_html(saved) == saved
    for kept in ("<table", "style=", "href="):
        assert kept in saved or kept not in (EDITOR_FIXTURES / name).read_text(
            encoding="utf-8"
        )


# --- The warning never blocks activation or resume (I-100 go-live item 3) -----------

HIDDEN = '<p>Hi</p><!--[if mso]><a href="{{unsubscribe_link}}">U</a><![endif]-->'


def _preflight_with_only_the_sequence_check() -> Any:
    """A PreflightService whose other checks all pass, so only the sequence
    check (with its unsubscribe warning) decides the result."""
    service = object.__new__(PreflightService)
    service.session = None
    service.repo = SimpleNamespace(
        get_campaign=lambda **_k: {
            "id": "00000000-0000-4000-8000-000000000001",
            "campaign_type": "STANDARD",
            "current_settings_id": None,
        },
        count_unfinished_supplement_jobs=lambda **_k: 0,
        count_failed_planning_jobs=lambda **_k: 0,
    )
    service.sequences = SimpleNamespace(
        get_sequence=lambda _c, _id: SimpleNamespace(steps=[_step(HIDDEN)])
    )
    for name in (
        "_check_personalization",
        "_check_mailboxes",
        "_check_resume_mailboxes",
        "_check_copies",
        "_check_recipient_caps",
        "_check_audience",
        "_check_empty_variables",
        "_check_settings",
        "_check_resume_window",
        "_check_compliance",
    ):
        setattr(service, name, lambda *_a, **_k: None)
    return service


def test_activation_preflight_is_ready_with_the_warning() -> None:
    # ActivationService.activate refuses only when `ready` is false.
    context = SimpleNamespace(workspace_id="w")
    result = _preflight_with_only_the_sequence_check().run(
        context, "00000000-0000-4000-8000-000000000001"
    )
    assert result.ready is True
    assert result.errors == []
    assert [w.code for w in result.warnings] == ["unsubscribe_link_not_visible"]


def test_resume_preflight_does_not_check_it() -> None:
    # Resume revalidates mailboxes, copies, limits and settings, not the frozen
    # sequence, so the warning cannot block (or even appear on) a resume.
    service = _preflight_with_only_the_sequence_check()
    campaign = service.repo.get_campaign()
    result = service.run_for_resume(SimpleNamespace(workspace_id="w"), campaign)
    assert result.ready is True
    assert result.warnings == []
