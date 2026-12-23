from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable
from html.parser import HTMLParser

from app.modules.templates.variables import UNSUBSCRIBE_PLACEHOLDER

_DISALLOWED_TAGS = frozenset({
    "script",
    "style",
    "iframe",
    "object",
    "embed",
    "applet",
    "form",
    "input",
    "button",
    "select",
    "textarea",
    "link",
    "meta",
    "base",
    "frame",
    "frameset",
})

_UNSAFE_SCHEMES_RE = re.compile(
    r"^(?:\s*(?:javascript|vbscript|data):)", re.IGNORECASE
)
_DANGEROUS_STYLE_RE = re.compile(
    r"(?:expression|behavior|javascript:|vbscript:)", re.IGNORECASE
)


class _SafePreviewHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.output: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_lower = tag.lower()
        if tag_lower in _DISALLOWED_TAGS:
            self._skip_depth += 1
            return

        if self._skip_depth > 0:
            return

        safe_attrs: list[str] = []
        for attr_name, attr_val in attrs:
            attr_lower = attr_name.lower()

            # Strip all event handlers (onclick, onerror, onload, etc.)
            if attr_lower.startswith("on"):
                continue

            val_str = attr_val or ""

            # Check URI schemes for href and src
            if attr_lower in {"href", "src", "action", "formaction"}:
                # Decode and strip control characters
                clean_val = re.sub(r"[\x00-\x1f\s]+", "", val_str)
                if _UNSAFE_SCHEMES_RE.search(clean_val):
                    continue

            # Strip dangerous style constructs
            if attr_lower == "style":
                if _DANGEROUS_STYLE_RE.search(val_str):
                    continue

            # Escape attribute value
            escaped_val = (
                val_str.replace("&", "&amp;")
                .replace('"', "&quot;")
                .replace("<", "&lt;")
                .replace(">", "&gt;")
            )
            safe_attrs.append(f'{attr_name}="{escaped_val}"')

        attr_str = f" {' '.join(safe_attrs)}" if safe_attrs else ""
        self.output.append(f"<{tag}{attr_str}>")

    def handle_endtag(self, tag: str) -> None:
        tag_lower = tag.lower()
        if tag_lower in _DISALLOWED_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return

        if self._skip_depth > 0:
            return

        self.output.append(f"</{tag}>")

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        # Escape raw characters in data
        escaped_data = (
            data.replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
        )
        self.output.append(escaped_data)

    def handle_entityref(self, name: str) -> None:
        if self._skip_depth > 0:
            return
        self.output.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        if self._skip_depth > 0:
            return
        self.output.append(f"&#{name};")


# --- the email sanitizer (ADR-0025) ------------------------------------------
#
# One allow-list for every authored email body: step save, preview, test send
# and so send. It keeps real-world email layout HTML (documents, <style>,
# tables with presentational attributes, class/id/style, MSO conditional
# comments) and removes only what can run code, load a page or submit data.

_EMAIL_ALLOWED_TAGS = frozenset({
    "html", "head", "body", "title", "meta", "link", "style",
    "table", "thead", "tbody", "tfoot", "tr", "td", "th", "caption",
    "colgroup", "col",
    "div", "span", "p", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "li",
    "dl", "dt", "dd", "img", "a", "br", "hr", "center", "font",
    "strong", "b", "em", "i", "u", "s", "strike", "del", "ins", "sub", "sup",
    "small", "big", "blockquote", "pre", "code", "abbr", "address", "cite",
    "q", "mark", "wbr",
    # Word/Outlook's empty-paragraph marker; inert everywhere else.
    "o:p",
})  # fmt: skip
_EMAIL_VOID_TAGS = frozenset({"br", "hr", "img", "meta", "link", "col", "wbr"})
# Removed together with everything inside them.
_EMAIL_DROP_CONTENT_TAGS = frozenset({
    "script", "iframe", "object", "applet", "form", "button", "select",
    "textarea", "frameset", "noscript", "template", "svg", "math", "xml",
})  # fmt: skip
# Removed; they have no content (void), so they open no skip region.
_EMAIL_DROP_VOID_TAGS = frozenset(
    {"input", "base", "embed", "frame", "param", "keygen"}
)

_URL_ATTRS = frozenset({
    "href", "src", "background", "lowsrc", "dynsrc", "poster", "cite",
    "longdesc", "xlink:href", "action", "formaction", "data",
})  # fmt: skip
_ALWAYS_DROPPED_ATTRS = frozenset({"srcdoc"})
_SAFE_SCHEMES = frozenset({"http", "https", "mailto", "tel", "cid"})
_SCHEME_RE = re.compile(r"^([a-z][a-z0-9+.\-]*):", re.IGNORECASE)
_ATTR_NAME_RE = re.compile(r"^[a-z_:][a-z0-9_:.\-]*$")
_CONTROL_OR_SPACE_RE = re.compile(r"[\x00-\x20\x7f]+")

# An unclosed comment runs to the end (as in browsers); `.*?\*/` alone
# re-scanned to the end from every "/*" and was quadratic.
_CSS_COMMENT_RE = re.compile(r"/\*.*?(?:\*/|\Z)", re.DOTALL)
_CSS_ESCAPE_RE = re.compile(r"\\([0-9a-fA-F]{1,6})\s?")
_CSS_DANGER_RE = re.compile(
    r"expression\s*\(|javascript:|vbscript:|behavior\s*:|-moz-binding|@import",
    re.IGNORECASE,
)
_CSS_URL_RE = re.compile(r"url\s*\(\s*['\"]?\s*([^)'\"]*)", re.IGNORECASE)
# A CSS chunk: an @import statement, or text up to the next ; { or }.
_CSS_CHUNK_RE = re.compile(r"@import[^;]*;?|[^;{}]+", re.IGNORECASE)

# A comment whose text could act if a client parsed it as markup. Conditional
# comments are read by Outlook's Word engine, which runs no script, so VML and
# <style> inside them are kept; anything script-like removes the whole comment.
_COMMENT_DANGER_RE = re.compile(
    r"<\s*/?\s*(?:script|iframe|object|embed|applet|form|input|button|select|"
    r"textarea|svg|math|meta|base|frame|frameset)\b"
    r"|\bon[a-z]+\s*=|javascript:|vbscript:|data:|expression\s*\(|@import|--!>"
    # The footer goes before the last </body>; one inside a comment would hide it.
    r"|<\s*/\s*body\b",
    re.IGNORECASE,
)
# <!--[if mso]> ... <![endif]-->: what Outlook's Word engine reveals. Its
# content is sanitized like the body, plus the Office XML/VML islands.
_CONDITIONAL_COMMENT_RE = re.compile(
    r"(\[if\s[^\]<>]*\]>)(.*?)(<!\[endif\])?\Z", re.IGNORECASE | re.DOTALL
)
_OFFICE_TAG_PREFIXES = ("o:", "v:", "w:")
# Inside a conditional comment nothing may be hidden: an unclosed hidden
# element there would hide the unsubscribe footer in Outlook.
_ZERO_RE = re.compile(r"^[+-]?(?:0+\.?0*|\.0+)(?:[a-z%]+)?$")
_HIDING_VALUES: dict[str, Callable[[str], object]] = {
    "display": lambda v: v == "none",
    "visibility": lambda v: v in {"hidden", "collapse"},
    "mso-hide": lambda v: v == "all",
    "height": _ZERO_RE.match,
    "max-height": _ZERO_RE.match,
    "font-size": _ZERO_RE.match,
    "opacity": _ZERO_RE.match,
}
# Removed from <html>/<body> and from rules aimed at them, so authored CSS
# cannot clip the body and with it the footer.
_CLIP_PROPS = frozenset({
    "height", "max-height", "overflow", "overflow-x", "overflow-y", "clip",
    "clip-path", "position", "transform",
})  # fmt: skip
_VENDOR_PREFIX_RE = re.compile(r"^-(?:webkit|moz|ms|o)-")
_ROOT_SELECTOR_RE = re.compile(r"(?<![\w.#:-])(?:html|body)(?![\w-])|:root\b")
# What hides braces and semicolons from a scan: comments, strings, escapes.
_CSS_OPAQUE_RE = re.compile(
    r"/\*.*?(?:\*/|\Z)|\"(?:[^\"\\\n]|\\.)*\"?|'(?:[^'\\\n]|\\.)*'?|\\.",
    re.DOTALL,
)
_DOWNLEVEL_DECL_RE = re.compile(r"^(?:if\s[^<>]*|endif)$", re.IGNORECASE)
_DOCTYPE_RE = re.compile(r"^doctype(?:\s[^<>]*)?$", re.IGNORECASE)


def _url_allowed(value: str) -> bool:
    """http(s), mailto, tel, cid, or a scheme-less (relative / #anchor) URL.

    A value starting with `{{` is refused: a lead variable could then supply
    the scheme (javascript:) after render-time HTML escaping, which does not
    neutralise schemes.
    """
    compact = _CONTROL_OR_SPACE_RE.sub("", value)
    if compact.startswith("{{"):
        return False
    scheme = _SCHEME_RE.match(compact)
    return scheme is None or scheme.group(1).lower() in _SAFE_SCHEMES


def _css_decode(css: str) -> str:
    """CSS with comments removed and escapes decoded."""
    decoded = _CSS_COMMENT_RE.sub("", css)
    return _CSS_ESCAPE_RE.sub(
        lambda m: chr(int(m.group(1), 16)) if int(m.group(1), 16) < 0x110000 else "",
        decoded,
    ).replace("\\", "")


def _css_unsafe(css: str) -> bool:
    """True when CSS could run script or load an unsafe URL. Comments and
    escapes are decoded first, so `e\\78 pression(` or `java/**/script:` are
    caught."""
    decoded = _css_decode(css)
    if _CSS_DANGER_RE.search(decoded):
        return True
    return any(not _url_allowed(m.group(1)) for m in _CSS_URL_RE.finditer(decoded))


def _sanitize_css(css: str) -> tuple[str, bool]:
    """(safe CSS, whether anything was removed). Safe CSS is returned
    unchanged; otherwise each unsafe declaration or @import is dropped, and if
    the remainder is still unsafe (an obfuscation spanning chunks) all of it."""
    if not _css_unsafe(css):
        return css, False
    kept = _CSS_CHUNK_RE.sub(
        lambda m: "" if _css_unsafe(m.group(0)) else m.group(0), css
    )
    return ("" if _css_unsafe(kept) else kept), True


def _css_mask(css: str) -> str:
    """Same length, with comments, strings and escapes blanked, so a scan for
    { } ; sees only real ones."""
    return _CSS_OPAQUE_RE.sub(lambda m: " " * len(m.group(0)), css)


def _declaration(piece: str) -> tuple[str, str]:
    name, _, value = _css_decode(piece).partition(":")
    value = value.strip().lower()
    if value.endswith("!important"):
        value = value[: -len("!important")].strip()
    return _VENDOR_PREFIX_RE.sub("", name.strip().lower()), value


def _drop_declarations(
    css: str, drop: Callable[[str, str], bool]
) -> tuple[str, bool]:
    """(css without the declarations `drop(name, value)` is true for, whether
    any went). The rest is kept byte for byte."""
    masked = _css_mask(css)
    kept: list[str] = []
    changed = False
    start = 0
    for end in [i for i, ch in enumerate(masked) if ch == ";"] + [len(css)]:
        piece = css[start:end]
        if drop(*_declaration(piece)):
            changed = True
        else:
            kept.append(piece)
        start = end + 1
    return (";".join(kept), True) if changed else (css, False)


def _hides(name: str, value: str) -> bool:
    check = _HIDING_VALUES.get(name)
    return bool(check and check(value))


def _clips(name: str, value: str) -> bool:
    return name in _CLIP_PROPS


def _strip_root_clipping(css: str) -> tuple[str, bool]:
    """Remove _CLIP_PROPS from rules whose selector names html, body or :root
    (`html,body`, `body > *`, inside @media too); the rest of a rule stays."""
    masked = _css_mask(css)
    braces = [(i, ch) for i, ch in enumerate(masked) if ch in "{}"]
    out: list[str] = []
    copied = 0
    selector_start = 0
    changed = False
    for index, (pos, ch) in enumerate(braces):
        if ch == "}":
            selector_start = pos + 1
            continue
        following = braces[index + 1] if index + 1 < len(braces) else None
        if following is None or following[1] == "{":
            selector_start = pos + 1  # an @media / @supports prelude
            continue
        selector = _css_decode(css[selector_start:pos]).lower()
        if _ROOT_SELECTOR_RE.search(selector):
            block, dropped = _drop_declarations(css[pos + 1 : following[0]], _clips)
            if dropped:
                out.append(css[copied : pos + 1])
                out.append(block)
                copied = following[0]
                changed = True
    out.append(css[copied:])
    return "".join(out), changed


def _escape_attr(value: str) -> str:
    return (
        value.replace("&", "&amp;")
        .replace('"', "&quot;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def _plural(count: int, label: str) -> str:
    return f"{count} {label}" if count == 1 else f"{count} {label}s"


class _EmailHTMLParser(HTMLParser):
    """Allow-list sanitizer for email bodies (ADR-0025).

    Every kept tag is re-serialized from its parsed attributes (values quoted
    and escaped), so a malformed tag cannot mean one thing here and another in
    a mail client. Output is a fixed point: sanitizing it again returns it
    unchanged. Text keeps `{{variable|fallback}}` placeholders intact.
    """

    def __init__(self, *, conditional: bool = False) -> None:
        super().__init__(convert_charrefs=True)
        # The content of an Outlook conditional comment, sanitized on its own.
        self._conditional = conditional
        self.output: list[str] = []
        self.removed: dict[str, int] = {}
        self._skip_depth = 0
        self._in_style = False
        # Elements still open at the end are closed there, so nothing left
        # open (<style>, <title>, a display:none <div>) swallows the footer.
        self._open: list[str] = []
        self._open_count: Counter[str] = Counter()
        self._open_downlevel = 0

    def closing_markup(self) -> str:
        if self._conditional:
            # Ghost tables open in one comment and close in another; only a
            # raw-text element left open would swallow what follows.
            return "".join(
                f"</{tag}>" for tag in reversed(self._open) if tag in {"style", "title"}
            )
        # An unclosed <p> is left: a stray </p> adds a blank paragraph, and the
        # footer's <div> closes the <p> anyway.
        closers = "".join(f"</{tag}>" for tag in reversed(self._open) if tag != "p")
        return closers + "<![endif]>" * self._open_downlevel

    def _office(self, tag: str) -> bool:
        """Office XML/VML (<xml>, <o:*>, <v:*>, <w:*>): only in conditional
        comments, where only Outlook's Word engine reads them."""
        return self._conditional and (
            tag == "xml" or tag.startswith(_OFFICE_TAG_PREFIXES)
        )

    def _note(self, label: str) -> None:
        self.removed[label] = self.removed.get(label, 0) + 1

    def _safe_attrs(self, tag: str, attrs: list[tuple[str, str | None]]) -> str | None:
        """The serialized attributes, or None when the whole tag must go."""
        values = {name.lower(): (value or "") for name, value in attrs}
        if tag == "meta" and values.get("http-equiv", "").strip().lower() in {
            "refresh",
            "set-cookie",
        }:
            self._note("meta refresh")
            return None
        parts: list[str] = []
        for raw_name, raw_value in attrs:
            name = raw_name.lower()
            if name.startswith("on"):
                self._note(f"{name} attribute")
                continue
            if (
                name in _ALWAYS_DROPPED_ATTRS
                or not _ATTR_NAME_RE.match(name)
                or (self._conditional and name == "hidden")
            ):
                self._note(f"{name} attribute")
                continue
            if raw_value is None:
                parts.append(name)
                continue
            value = raw_value
            # The author's unsubscribe link: only the send path fills it, with
            # an https URL it builds, never lead data (ADR-0029). Only as a
            # link target: as an image or CSS URL a client would fetch it.
            unsubscribe = (
                name == "href"
                and _CONTROL_OR_SPACE_RE.sub("", value) == UNSUBSCRIBE_PLACEHOLDER
            )
            if name in _URL_ATTRS and not unsubscribe and not _url_allowed(value):
                self._note("unsafe link")
                continue
            if name == "srcset" and not all(
                _url_allowed(candidate.strip().split(" ")[0])
                for candidate in value.split(",")
                if candidate.strip()
            ):
                self._note("unsafe link")
                continue
            if name == "style":
                value, changed = _sanitize_css(value)
                if changed:
                    self._note("unsafe style")
                if self._conditional:
                    value, hidden = _drop_declarations(value, _hides)
                    if hidden:
                        self._note("hiding style in an Outlook comment")
                if tag in {"html", "body"}:
                    value, clipped = _drop_declarations(value, _clips)
                    if clipped:
                        self._note("body clipping style")
                if not value.strip():
                    continue
            parts.append(f'{name}="{_escape_attr(value)}"')
        return f" {' '.join(parts)}" if parts else ""

    def _start(
        self, tag: str, attrs: list[tuple[str, str | None]], closed: bool
    ) -> None:
        tag = tag.lower()
        office = self._office(tag)
        if tag in _EMAIL_DROP_CONTENT_TAGS and not office:
            self._note("script" if tag == "script" else f"<{tag}> element")
            # A self-closed one (<script/>) has no end tag to close a region.
            if not closed:
                self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if tag in _EMAIL_DROP_VOID_TAGS:
            self._note(f"<{tag}> element")
            return
        if tag not in _EMAIL_ALLOWED_TAGS and not office:
            self._note(f"unsupported <{tag}> tag")
            return
        attr_str = self._safe_attrs(tag, attrs)
        if attr_str is None:
            return
        if closed:
            self.output.append(f"<{tag}{attr_str} />")
            return
        self.output.append(f"<{tag}{attr_str}>")
        if tag not in _EMAIL_VOID_TAGS:
            self._open.append(tag)
            self._open_count[tag] += 1
        if tag == "style":
            self._in_style = True

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._start(tag, attrs, closed=False)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._start(tag, attrs, closed=True)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        office = self._office(tag)
        if tag in _EMAIL_DROP_CONTENT_TAGS and not office:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth > 0 or (tag not in _EMAIL_ALLOWED_TAGS and not office):
            return
        if tag == "style":
            self._in_style = False
        if tag in _EMAIL_VOID_TAGS:
            return
        if self._open_count[tag]:
            # Like a browser: the end tag closes everything opened after it.
            while (closed := self._open.pop()) != tag:
                self._open_count[closed] -= 1
            self._open_count[tag] -= 1
        self.output.append(f"</{tag}>")

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._in_style:
            css, changed = _sanitize_css(data)
            if changed:
                self._note("unsafe style")
            css, clipped = _strip_root_clipping(css)
            if clipped:
                self._note("body clipping style")
            # Nothing inside <style> may end the element early.
            self.output.append(css.replace("</", "<\\/"))
            return
        self.output.append(
            data.replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace("\xa0", "&nbsp;")
        )

    def handle_comment(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        # Browsers end "<!-->" and "<!--->" at once; Python reads on to the next
        # "-->", so the markup in between would skip this sanitizer.
        if data.startswith((">", "->")):
            self._note("malformed comment")
            return
        if _COMMENT_DANGER_RE.search(data):
            self._note("comment with active content")
            return
        conditional = _CONDITIONAL_COMMENT_RE.match(data)
        if conditional and not self._conditional:
            opening, inner, endif = conditional.groups()
            # "<!--[if !mso]><!-->" reveals what follows; nothing inside it.
            if inner.strip() not in {"", "<!"}:
                data = self._sanitize_conditional(opening, inner, endif or "")
                if not data:
                    return
        self.output.append(f"<!--{data}-->")

    def _sanitize_conditional(self, opening: str, inner: str, endif: str) -> str:
        """The comment text with its content sanitized; unchanged when nothing
        needed removing, so Word's own markup stays byte for byte."""
        sub = _EmailHTMLParser(conditional=True)
        sub.feed(inner)
        sub.close()
        closers = sub.closing_markup()
        if not sub.removed and not closers:
            return f"{opening}{inner}{endif}"
        for label, count in sub.removed.items():
            self.removed[label] = self.removed.get(label, 0) + count
        data = f"{opening}{''.join(sub.output)}{closers}{endif}"
        # Re-serialized CSS (selectors keep ">") must not end the comment early.
        if "-->" in data or "--!>" in data:
            self._note("comment with active content")
            return ""
        return data

    def unknown_decl(self, data: str) -> None:
        # Word's downlevel-revealed <![if !supportLists]> ... <![endif]>.
        if self._skip_depth == 0 and _DOWNLEVEL_DECL_RE.match(data.strip()):
            self.output.append(f"<![{data}]>")
            if data.strip().lower() == "endif":
                self._open_downlevel = max(0, self._open_downlevel - 1)
            else:
                self._open_downlevel += 1

    def handle_decl(self, decl: str) -> None:
        if self._skip_depth == 0 and _DOCTYPE_RE.match(decl.strip()):
            self.output.append(f"<!{decl}>")


def sanitize_email_html_report(html_content: str) -> tuple[str, list[str]]:
    """Sanitize an email body and say what was removed, e.g.
    ["1 script", "2 onclick attributes"] (empty when nothing was)."""
    if not html_content:
        return "", []
    parser = _EmailHTMLParser()
    parser.feed(html_content)
    parser.close()
    removed = [_plural(count, label) for label, count in parser.removed.items()]
    return "".join(parser.output) + parser.closing_markup(), removed


def sanitize_email_html(html_content: str) -> str:
    """Sanitize authored email body HTML for storage, preview and sending.

    Applied when a step's body is written, never to legacy rows on unrelated
    saves. See _EmailHTMLParser and ADR-0025 for the policy.
    """
    return sanitize_email_html_report(html_content)[0]


def sanitize_html_preview(html_content: str) -> str:
    """Sanitize customer-authored HTML for safe application preview.

    Removes active scripts, dangerous tags, event handlers, and unsafe URL schemes.
    Preserves formatting elements (p, div, a, img, table, b, i, span, etc.).
    """
    if not html_content:
        return ""

    parser = _SafePreviewHTMLParser()
    parser.feed(html_content)
    parser.close()
    return "".join(parser.output)
