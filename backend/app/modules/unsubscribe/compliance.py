from __future__ import annotations

import re
from dataclasses import dataclass
from html import escape
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlparse
from uuid import UUID

from app.core.config import Settings
from app.core.errors import AppError
from app.modules.templates.variables import (
    UNSUBSCRIBE_PLACEHOLDER,
    strip_style_blocks,
    style_block_spans,
)
from app.modules.tracking.pixel import inject_open_pixel
from app.modules.unsubscribe.tokens import make_unsubscribe_token

UNSUBSCRIBE_PATH_PREFIX = "/api/v1/unsubscribe/"
POSTAL_ADDRESS_MAX_CHARS = 500
FOOTER_TEXT_MAX_CHARS = 300
DEFAULT_FOOTER_TEXT = (
    "If you would rather not hear from us, you can unsubscribe at any time."
)

_BODY_CLOSE_RE = re.compile(r"</body\s*>", re.IGNORECASE)


def unsubscribe_ready(settings: Settings) -> bool:
    """Campaign mail is only sent when a valid signed link can be built, so an
    unconfigured environment can never send an email without an opt-out."""
    if not (settings.unsubscribe_signing_key and settings.unsubscribe_base_url):
        return False
    parsed = urlparse(settings.unsubscribe_base_url)
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def unsubscribe_url(settings: Settings, workspace_id: UUID, message_id: UUID) -> str:
    token = make_unsubscribe_token(
        workspace_id, message_id, settings.unsubscribe_signing_key
    )
    base = settings.unsubscribe_base_url.rstrip("/")
    return f"{base}{UNSUBSCRIBE_PATH_PREFIX}{token}"


def unsubscribe_headers(url: str) -> tuple[tuple[str, str], ...]:
    """RFC 2369 / RFC 8058 headers: mailbox providers show their own unsubscribe
    button, and POST to the URL to opt a recipient out without a page visit."""
    return (
        ("List-Unsubscribe", f"<{url}>"),
        ("List-Unsubscribe-Post", "List-Unsubscribe=One-Click"),
    )


@dataclass(frozen=True)
class ComplianceInfo:
    postal_address: str = ""
    footer_text: str = ""


def read_compliance(defaults: Any) -> ComplianceInfo:
    """The workspace's footer settings from `workspaces.defaults.compliance`.
    Anything malformed reads as "not set" rather than raising."""
    section = defaults.get("compliance") if isinstance(defaults, dict) else None
    if not isinstance(section, dict):
        return ComplianceInfo()
    address = section.get("postal_address")
    text = section.get("footer_text")
    return ComplianceInfo(
        postal_address=address.strip()[:POSTAL_ADDRESS_MAX_CHARS]
        if isinstance(address, str)
        else "",
        footer_text=text.strip()[:FOOTER_TEXT_MAX_CHARS]
        if isinstance(text, str)
        else "",
    )


def validate_compliance_section(section: Any) -> dict[str, str]:
    """Check the `compliance` object before it is saved to `workspaces.defaults`.

    Reading is forgiving (see `read_compliance`); writing is strict, so what is
    stored is always well formed: only the two known text fields, trimmed and
    length-capped. Raises a 422 AppError otherwise.
    """
    if not isinstance(section, dict):
        raise AppError(
            "validation_error", "compliance must be an object", status_code=422
        )
    limits = {
        "postal_address": POSTAL_ADDRESS_MAX_CHARS,
        "footer_text": FOOTER_TEXT_MAX_CHARS,
    }
    unknown = sorted(set(section) - set(limits))
    if unknown:
        raise AppError(
            "validation_error",
            f"Unknown compliance field(s): {', '.join(unknown)}",
            status_code=422,
        )
    clean: dict[str, str] = {}
    for name, max_chars in limits.items():
        value = section.get(name, "")
        if not isinstance(value, str):
            raise AppError(
                "validation_error", f"{name} must be text", status_code=422
            )
        value = value.strip()
        if len(value) > max_chars:
            raise AppError(
                "validation_error",
                f"{name} must be at most {max_chars} characters",
                status_code=422,
            )
        clean[name] = value
    return clean


# Inline !important beats any rule in the body's own <style>, so authored CSS
# (`div:last-child{display:none!important}`) cannot hide the footer.
_FOOTER_KEEP_VISIBLE = (
    "visibility:visible!important;opacity:1!important;position:static!important;"
    "transform:none!important;clip-path:none!important;font-size:12px!important;"
    "color:#6b7280!important;"
)


def build_footer_html(url: str, info: ComplianceInfo, *, link: bool = True) -> str:
    """The footer; with link=False (the body has its own unsubscribe link) only
    the postal address, or nothing when none is set."""
    lines = [escape(info.footer_text or DEFAULT_FOOTER_TEXT)] if link else []
    if info.postal_address:
        lines.append(
            "<br>".join(escape(part) for part in info.postal_address.splitlines())
        )
    if not lines:
        return ""
    if link:
        lines.append(
            f'<a href="{escape(url, quote=True)}" style="display:inline!important;'
            f'{_FOOTER_KEEP_VISIBLE}">Unsubscribe</a>'
        )
    return (
        '<div style="display:block!important;height:auto!important;'
        "max-height:none!important;overflow:visible!important;"
        f"{_FOOTER_KEEP_VISIBLE}"
        "margin-top:24px;padding-top:12px;border-top:1px solid #e5e7eb;"
        'font-family:Arial,Helvetica,sans-serif;line-height:1.5">'
        + "<br>".join(lines)
        + "</div>"
    )


def build_footer_text(url: str, info: ComplianceInfo, *, link: bool = True) -> str:
    if not link:
        return f"--\n{info.postal_address}" if info.postal_address else ""
    parts = ["--", info.footer_text or DEFAULT_FOOTER_TEXT, f"Unsubscribe: {url}"]
    if info.postal_address:
        parts.append(info.postal_address)
    return "\n".join(parts)


def has_unsubscribe_placeholder(html: str) -> bool:
    """True when the rendered body carries the author's {{unsubscribe_link}}
    outside <style> (ADR-0029); the footer link is then not added again."""
    return UNSUBSCRIBE_PLACEHOLDER in strip_style_blocks(html)


def fill_unsubscribe_placeholder(html: str, url: str) -> str:
    """The placeholder (outside <style>) replaced with the message's link."""
    link = escape(url, quote=True)
    pieces: list[str] = []
    last = 0
    for start, end in style_block_spans(html):
        pieces.append(html[last:start].replace(UNSUBSCRIBE_PLACEHOLDER, link))
        pieces.append(html[start:end])
        last = end
    pieces.append(html[last:].replace(UNSUBSCRIBE_PLACEHOLDER, link))
    return "".join(pieces)


_HIDING_STYLE_RE = re.compile(
    r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden|mso-hide\s*:\s*all)",
    re.IGNORECASE,
)


class _PlaceholderFinder(HTMLParser):
    """Is the placeholder an href or text that a reader can see? Comments
    (Outlook-only conditional ones too) are skipped by HTMLParser; elements
    hidden by their inline style hide what is inside them."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.visible = False
        self._open: list[tuple[str, bool]] = []
        self._raw = 0

    def _hidden(self) -> bool:
        return any(hidden for _, hidden in self._open)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        hidden = bool(_HIDING_STYLE_RE.search(values.get("style") or ""))
        if (
            tag == "a"
            and not hidden
            and not self._hidden()
            and (values.get("href") or "").strip() == UNSUBSCRIBE_PLACEHOLDER
        ):
            self.visible = True
        if tag in {"style", "script", "title"}:
            self._raw += 1
        if tag not in _VOID_TAGS:
            self._open.append((tag, hidden))

    def handle_endtag(self, tag: str) -> None:
        if tag in {"style", "script", "title"}:
            self._raw = max(0, self._raw - 1)
        if any(name == tag for name, _ in self._open):
            while self._open.pop()[0] != tag:
                pass

    def handle_data(self, data: str) -> None:
        if UNSUBSCRIBE_PLACEHOLDER in data and not self._raw and not self._hidden():
            self.visible = True


def unsubscribe_link_visible(html: str) -> bool | None:
    """None when the body has no {{unsubscribe_link}}; otherwise whether a
    reader sees it (as a link target or as text). False means the email goes
    out with neither a visible link nor the footer link (preflight warns)."""
    if not has_unsubscribe_placeholder(html):
        return None
    finder = _PlaceholderFinder()
    finder.feed(html)
    finder.close()
    return finder.visible


def inject_footer(html: str, footer_html: str) -> str:
    """Add the footer to an HTML body (before </body> when present)."""
    matches = list(_BODY_CLOSE_RE.finditer(html))
    if matches:
        last = matches[-1]
        return html[: last.start()] + footer_html + html[last.start() :]
    return html + footer_html


def compose_campaign_body(
    body_html: str,
    *,
    unsubscribe_link: str,
    info: ComplianceInfo,
    pixel_url: str | None = None,
) -> tuple[str, str]:
    """The HTML and plain-text parts a campaign email goes out with: the rendered
    body plus the footer and, when given, the open pixel (inside <body> for a
    full document). The send path and the editor preview both use it, so the
    preview shows what is sent (ADR-0025). A body with its own
    {{unsubscribe_link}} gets the link there and no footer link (ADR-0029)."""
    footer_link = not has_unsubscribe_placeholder(body_html)
    if not footer_link:
        body_html = fill_unsubscribe_placeholder(body_html, unsubscribe_link)
    footer_text = build_footer_text(unsubscribe_link, info, link=footer_link)
    text = html_to_text(body_html) + ("\n\n" + footer_text if footer_text else "")
    footer_html = build_footer_html(unsubscribe_link, info, link=footer_link)
    html = inject_footer(body_html, footer_html)
    if pixel_url:
        html = inject_open_pixel(html, pixel_url)
    return html, text


_BLOCK_TAGS = {
    "p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6",
    "blockquote", "table", "ul", "ol",
}  # fmt: skip
_SKIP_TAGS = {"script", "style", "head", "title"}
_CELL_TAGS = {"td", "th"}
_VOID_TAGS = {"br", "hr", "img", "meta", "link", "col", "wbr", "input"}
# Hidden elements (the pre-header, preheader spans of templates) are not text.
_HIDDEN_STYLE_RE = re.compile(r"display\s*:\s*none", re.IGNORECASE)
# A paragraph holding only <br> or &nbsp; is a blank line the author typed.
_BLANK_PARAGRAPH_RE = re.compile(
    r"<p(?:\s[^<>]*)?>\s*(?:<br\s*/?>|&nbsp;|\xa0)\s*</p>", re.IGNORECASE
)
_BLANK_LINE_MARK = "\x00"  # cannot occur in stored text


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0
        self._href: str | None = None
        self._link_text: list[str] = []
        self._hidden_tag: str | None = None
        self._hidden_depth = 0
        self._pre = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._hidden_tag is not None:
            self._hidden_depth += tag == self._hidden_tag
            return
        style = dict(attrs).get("style") or ""
        if tag not in _VOID_TAGS and _HIDDEN_STYLE_RE.search(style):
            self._hidden_tag, self._hidden_depth = tag, 1
            return
        if tag == "pre":
            self._pre += 1
        if tag in _SKIP_TAGS:
            self._skip += 1
        elif tag in _CELL_TAGS:
            # Cells of one row stay on one line, separated.
            self.parts.append(" ")
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")
            if tag == "li":
                self.parts.append("- ")
        elif tag == "a":
            self._href = dict(attrs).get("href")
            self._link_text = []

    def handle_endtag(self, tag: str) -> None:
        if self._hidden_tag is not None:
            if tag == self._hidden_tag:
                self._hidden_depth -= 1
                if self._hidden_depth == 0:
                    self._hidden_tag = None
            return
        if tag == "pre":
            self._pre = max(0, self._pre - 1)
        if tag in _SKIP_TAGS:
            self._skip = max(0, self._skip - 1)
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")
        elif tag == "a":
            href, shown = self._href, "".join(self._link_text).strip()
            self._href = None
            if href and href.startswith(("http://", "https://")) and href != shown:
                self.parts.append(f" ({href})")

    def handle_data(self, data: str) -> None:
        if self._skip or self._hidden_tag is not None:
            return
        # Source line breaks are spaces in HTML (cells written one per line must
        # not become separate lines); only <pre> keeps them.
        if not self._pre:
            data = re.sub(r"[ \t\r\n]+", " ", data)
        self.parts.append(data)
        if self._href is not None:
            self._link_text.append(data)


def html_to_text(html: str) -> str:
    """A readable plain-text alternative for an HTML body. Spam filters score a
    message with a missing or placeholder text part, and some clients show it.
    Each blank paragraph adds one blank line; other runs of newlines collapse."""
    extractor = _TextExtractor()
    extractor.feed(_BLANK_PARAGRAPH_RE.sub(f"<p>{_BLANK_LINE_MARK}</p>", html))
    extractor.close()
    text = "".join(extractor.parts).replace("\xa0", " ")
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    collapsed = re.sub(r"\n{3,}", "\n\n", "\n".join(lines))
    spaced = re.sub(
        rf"\n*(?:{_BLANK_LINE_MARK}\n*)+",
        lambda m: "\n" * (2 + m.group().count(_BLANK_LINE_MARK)),
        collapsed,
    )
    return spaced.strip()
