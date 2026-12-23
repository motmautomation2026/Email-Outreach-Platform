"""I-98: layout HTML written by the visual editor (tables, styled divs, <font>,
styled links) reaches the recipient unchanged: the safety sanitizer keeps it
byte for byte, so a VISUAL step saves and sends what the editor shows."""

from __future__ import annotations

import pytest

from app.modules.templates.sanitizer import sanitize_email_html_report

# The visual editor's output for tests/fixtures/email-html/instantly-paste.html
# and a Gmail signature (see email-visual-roundtrip.test.ts).
EDITOR_OUTPUT = [
    '<div style="font-family: Arial, sans-serif; font-size: 14px; color: #222222;">'
    "<div>Dear {{first_name}} ,</div><div><br></div>"
    '<table style="border-collapse: collapse; width: 100%;" cellpadding="0" cellspacing="0" border="0">'
    '<tbody><tr><td style="width: 24px; vertical-align: top; color: #c0392b;" valign="top">▸</td>'
    '<td style="padding: 0 0 6px 0;">Laser cutting up to 25 mm, shipped in 5 days</td></tr></tbody></table>'
    '<div>Best,<br>Sam<br><a style="color: #1a73e8;" href="https://northwind.example.com">northwind.example.com</a></div></div>',
    '<div dir="ltr" class="gmail_signature"><table cellpadding="0" cellspacing="0" style="font-family:Arial">'
    '<tbody><tr><td valign="top" style="padding-right:12px"><img src="cid:photo-1" width="72" height="72" alt="J"></td>'
    '<td valign="top"><font color="#0b5394" size="4"><strong>Jordan Lee</strong></font><br>'
    '<a href="tel:+15550100" style="color:#444444;text-decoration:none">+1 555 0100</a></td></tr></tbody></table></div>',
    '<table width="600" align="center" bgcolor="#ffffff" role="presentation"><thead><tr bgcolor="#f0f4f8">'
    '<th align="left" colspan="2" style="border:1px solid #ddd">Head</th></tr></thead></table>',
]


@pytest.mark.parametrize("html", EDITOR_OUTPUT)
def test_visual_editor_layout_is_kept_exactly(html: str) -> None:
    sanitized, removed = sanitize_email_html_report(html)
    assert removed == []
    assert sanitized == html
