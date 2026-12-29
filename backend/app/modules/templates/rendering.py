from __future__ import annotations

import html
import re
from collections.abc import Mapping
from typing import Any

from app.modules.leads.fields import PROFILE_FIELD_NAMES
from app.modules.templates.variables import (
    _PLACEHOLDER_RE,
    UNSUBSCRIBE_PLACEHOLDER,
    UNSUBSCRIBE_VARIABLE,
    VARIABLE_ALIASES,
    style_block_spans,
)

DEFAULT_SAMPLE_DATA: dict[str, Any] = {
    "first_name": "Alex",
    "last_name": "Taylor",
    "company": "Acme Corp",
    "company_name": "Acme Corp",
    "title": "Head of Growth",
    "job_title": "Head of Growth",
    "email": "alex.taylor@acme.example.com",
    "phone": "+1 (415) 555-0132",
    "department": "Growth",
    "experience_years": 12,
    "linkedin_url": "https://www.linkedin.com/in/alex-taylor",
    "website": "https://alextaylor.example.com",
    "city": "San Francisco",
    "state": "California",
    "country": "United States",
    "company_website": "https://acme.example.com",
    "company_industry": "Software",
    "company_founded_year": 2010,
    "company_linkedin_url": "https://www.linkedin.com/company/acme",
    "custom_fields": {
        "industry": "Software",
        "city": "San Francisco",
    },
}


def build_lead_render_context(lead: Mapping[str, Any]) -> dict[str, Any]:
    """Convert a lead database row or dict into a standardized render context."""
    custom_fields = lead.get("custom_fields") or {}
    if not isinstance(custom_fields, dict):
        custom_fields = {}

    return {
        "first_name": lead.get("first_name"),
        "last_name": lead.get("last_name"),
        "company": lead.get("company"),
        "company_name": lead.get("company"),
        "title": lead.get("title"),
        "job_title": lead.get("title"),
        "email": lead.get("original_address") or lead.get("canonical_address") or lead.get("email"),
        **{name: lead.get(name) for name in PROFILE_FIELD_NAMES},
        "custom_fields": custom_fields,
    }


def resolve_variable_value(
    name: str, fallback: str | None, context_data: Mapping[str, Any]
) -> str:
    """Resolve single variable from context, falling back gracefully."""
    raw_value: Any = None

    if name in VARIABLE_ALIASES:
        canonical = VARIABLE_ALIASES[name]
        raw_value = context_data.get(canonical) or context_data.get(name)
    elif name in context_data:
        raw_value = context_data.get(name)
    elif name.startswith("custom."):
        key = name[len("custom.") :]
        custom_dict = context_data.get("custom_fields")
        if isinstance(custom_dict, dict):
            raw_value = custom_dict.get(key)
    elif name.startswith("custom_fields."):
        key = name[len("custom_fields.") :]
        custom_dict = context_data.get("custom_fields")
        if isinstance(custom_dict, dict):
            raw_value = custom_dict.get(key)

    if raw_value is not None and str(raw_value).strip() != "":
        return str(raw_value)

    if fallback is not None:
        return fallback

    return ""


# [^<>]: [^>] re-scans to the end from every "<p " and is quadratic.
_EMPTY_PARAGRAPH_RE = re.compile(r"(<p(?:\s[^<>]*)?>)[ \t\r\n]*(</p>)", re.IGNORECASE)

_PREHEADER_STYLE = (
    "display:none;max-height:0;overflow:hidden;opacity:0;mso-hide:all;"
    "font-size:1px;line-height:1px;color:transparent"
)
_PREHEADER_TARGET_LENGTH = 110
_BODY_OPEN_RE = re.compile(r"<body\b[^>]*>", re.IGNORECASE)


# I-99: wide images in visual-editor emails render as blocks, so two in one
# paragraph stack (as in the editor) instead of sitting side by side on a wide
# screen, and shrink on a phone. The sanitizer has already re-serialized every
# tag with quoted, escaped attributes, so a tag never contains "<" or ">".
_IMG_TAG_RE = re.compile(r"<img\b[^<>]*>", re.IGNORECASE)
_IMG_WIDTH_RE = re.compile(r'\swidth="\s*(\d+)\s*(?:px)?\s*"', re.IGNORECASE)
_IMG_STYLE_RE = re.compile(r'\sstyle="([^"]*)"', re.IGNORECASE)
_CSS_WIDTH_RE = re.compile(r"(?:^|;)\s*width\s*:\s*(\d+(?:\.\d+)?)px", re.IGNORECASE)
_BLOCK_IMAGE_MIN_WIDTH = 200
_BLOCK_IMAGE_STYLE = (
    ("display", "block"),
    ("max-width", "100%"),
    ("height", "auto"),
    ("border", "0"),
)


def _style_block_image(match: re.Match[str]) -> str:
    tag = match.group(0)
    style_match = _IMG_STYLE_RE.search(tag)
    style = style_match.group(1) if style_match else ""
    width = _IMG_WIDTH_RE.search(tag)
    css_width = _CSS_WIDTH_RE.search(style)
    for found in (width, css_width):
        if found and float(found.group(1)) < _BLOCK_IMAGE_MIN_WIDTH:
            return tag  # an icon: stays in line with the text
    present = {
        part.split(":", 1)[0].strip().lower()
        for part in style.split(";")
        if ":" in part
    }
    added = ";".join(
        f"{name}:{value}" for name, value in _BLOCK_IMAGE_STYLE if name not in present
    )
    if not added:
        return tag
    if style_match:
        merged = f"{style.rstrip().rstrip(';')};{added}" if style.strip() else added
        return f'{tag[: style_match.start(1)]}{merged}{tag[style_match.end(1) :]}'
    closer = " />" if tag.endswith("/>") else ">"
    head = tag[: -len(closer)] if tag.endswith(closer) else tag[:-1]
    return f'{head} style="{added}"{closer}'


def style_block_images(body_html: str) -> str:
    """Images at least 200 px wide (or with no width) get
    display:block;max-width:100%;height:auto;border:0, keeping any style they
    already have. Only for VISUAL steps: HTML-mode bodies are sent as written."""
    if "<img" not in body_html.lower():
        return body_html
    return _IMG_TAG_RE.sub(_style_block_image, body_html)


def render_preheader(preheader: str | None, context_data: Mapping[str, Any]) -> str:
    """Resolve variables in a pre-header. Returns plain text (not HTML-escaped)."""
    if not preheader or not preheader.strip():
        return ""
    rendered, _ = render_template_content(
        subject=preheader.strip(), body_html="", context_data=context_data
    )
    return rendered.strip()


def inject_preheader(body_html: str, rendered_preheader: str) -> str:
    """Prepend a hidden preview-text element to an already-rendered body.

    Mail clients show the first visible text after the subject as inbox preview
    text; a hidden leading element lets the sender control it. The padding of
    zero-width/nbsp entities stops clients pulling body text in after a short
    pre-header. Deterministic, so the content digest stays stable. An empty
    pre-header returns the body unchanged (legacy rows hash identically).
    """
    if not rendered_preheader:
        return body_html
    text = html.escape(rendered_preheader, quote=True)
    padding = "&zwnj;&nbsp;" * max(
        0, (_PREHEADER_TARGET_LENGTH - len(rendered_preheader)) // 2
    )
    element = f'<div style="{_PREHEADER_STYLE}">{text}{padding}</div>'
    # A full document keeps it inside <body>, never before <html> (ADR-0025).
    body_open = _BODY_OPEN_RE.search(body_html)
    if body_open:
        return body_html[: body_open.end()] + element + body_html[body_open.end() :]
    return element + body_html


# An empty value is rendered as NUL first (no lead value or body can hold one), so
# the gap it leaves before punctuation can be closed: "Dear ,", never sent (I-118).
_EMPTY = "\x00"
_EMPTY_GAP_RE = re.compile(
    r"(?:[ \t\xa0]|&nbsp;)((?:<[^<>/][^<>]*>)*)\x00((?:</[^<>]*>)*)(?=[,.;:!?])"
)
_MAX_ADJACENT_EMPTY = 4


def _close_empty_gaps(rendered: str) -> str:
    if _EMPTY not in rendered:
        return rendered
    # "Dear {{first_name}} {{last_name}},": closing one gap exposes the one before it.
    for _ in range(_MAX_ADJACENT_EMPTY):
        rendered, closed = _EMPTY_GAP_RE.subn(r"\1\2", rendered)
        if not closed:
            break
    return rendered.replace(_EMPTY, "")


def render_template_content(
    *, subject: str, body_html: str, context_data: Mapping[str, Any]
) -> tuple[str, str]:
    """Render subject and body_html with provided context data deterministically.

    In subject, placeholders are replaced with raw string values.
    In body_html, placeholders are replaced with HTML-escaped string values
    to ensure lead variables cannot inject arbitrary HTML tags into the email body.
    Empty paragraphs (the editor's blank lines) get a <br>, because mail clients
    draw an empty <p> at zero height. A variable with no value and no fallback also
    takes the space before it along when punctuation follows ("Dear," not "Dear ,").
    """

    def _replace_subject(m: re.Match[str]) -> str:
        var_name = m.group(1).strip()
        fallback = m.group(2)
        return resolve_variable_value(var_name, fallback, context_data) or _EMPTY

    def _replace_body(m: re.Match[str]) -> str:
        var_name = m.group(1).strip()
        if var_name == UNSUBSCRIBE_VARIABLE:
            return UNSUBSCRIBE_PLACEHOLDER  # filled per message at send time
        fallback = m.group(2)
        resolved = resolve_variable_value(var_name, fallback, context_data)
        return html.escape(resolved, quote=True) or _EMPTY

    rendered_subject = _close_empty_gaps(
        _PLACEHOLDER_RE.sub(_replace_subject, subject)
    )
    # Before substitution, so a paragraph emptied by a missing value stays hidden.
    body_html = _EMPTY_PARAGRAPH_RE.sub(r"\1<br>\2", body_html)
    # <style> blocks are copied as they are; placeholders render elsewhere.
    pieces: list[str] = []
    last = 0
    for start, end in style_block_spans(body_html):
        before = body_html[last:start]
        pieces.append(_PLACEHOLDER_RE.sub(_replace_body, before))
        pieces.append(body_html[start:end])
        last = end
    pieces.append(_PLACEHOLDER_RE.sub(_replace_body, body_html[last:]))
    rendered_body = _close_empty_gaps("".join(pieces))

    return rendered_subject, rendered_body
