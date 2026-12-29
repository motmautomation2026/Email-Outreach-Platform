"""I-118: an empty variable without a fallback never leaves "Dear ,"."""

from __future__ import annotations

import pytest

from app.modules.templates.rendering import render_template_content
from app.modules.templates.variables import variables_without_fallback


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("<p>Dear {{first_name}},</p>", "<p>Dear,</p>"),
        ("<p>Dear&nbsp;{{first_name}},</p>", "<p>Dear,</p>"),
        ("<p>Dear {{first_name}} {{last_name}},</p>", "<p>Dear,</p>"),
        ("<p>Dear <strong>{{first_name}}</strong>,</p>", "<p>Dear<strong></strong>,</p>"),
        ("<p>Dear {{first_name|there}},</p>", "<p>Dear there,</p>"),
        ("<p>Dear {{company}},</p>", "<p>Dear Acme,</p>"),
        # Only the gap in front of punctuation is closed; the author's text stays.
        ("<p>About {{first_name}} and you , ok</p>", "<p>About  and you , ok</p>"),
    ],
)
def test_empty_variable_leaves_no_gap_before_punctuation(body: str, expected: str) -> None:
    context = {"first_name": None, "last_name": "", "company": "Acme"}
    subject, rendered = render_template_content(
        subject="Hi {{first_name}}, a question", body_html=body, context_data=context
    )
    assert rendered == expected
    assert subject == "Hi, a question"


def test_variables_without_fallback() -> None:
    assert variables_without_fallback(
        "Hi {{first_name}} at {{company_name}}",
        "<style>a{b:{{last_name}}}</style>{{city|town}} {{ title | }} {{custom_fields.tier}} {{unsubscribe_link}}",
        None,
        "{{first_name|there}}",
    ) == {"first_name", "company", "title", "custom.tier"}
