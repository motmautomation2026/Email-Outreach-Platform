"""The workspace invitation email (ADR-0022 D5).

Every user-controlled value is HTML-escaped. No images, no tracking pixel, and
the link is used as-is (click tracking must stay off for the sending domain)."""

# ruff: noqa: E501  (inline-styled HTML email template)

from __future__ import annotations

from html import escape

from app.modules.notifications.transports import TransactionalEmailMessage

_SUBJECT_PART_MAX = 80


def _one_line(value: str, limit: int = _SUBJECT_PART_MAX) -> str:
    clean = " ".join(value.split())  # drops CR/LF/tabs and runs of spaces
    return clean if len(clean) <= limit else clean[: limit - 1] + "…"


def build_invitation_email(
    *,
    to_email: str,
    inviter_label: str,
    workspace_name: str,
    role_code: str,
    invite_url: str,
) -> TransactionalEmailMessage:
    inviter = _one_line(inviter_label)
    workspace = _one_line(workspace_name)
    subject = f"{inviter} invited you to join {workspace} on Outly"

    text = (
        f"{inviter} invited you to join {workspace} on Outly as {role_code}.\n\n"
        f"Accept the invitation:\n{invite_url}\n\n"
        "This link expires in 7 days and can be used once. "
        "If you weren't expecting this, you can ignore this email."
    )

    e_inviter, e_workspace, e_role = escape(inviter), escape(workspace), escape(role_code)
    e_url = escape(invite_url, quote=True)
    html = f"""<!doctype html>
<html><body style="margin:0;padding:24px;background:#f8fafc;font-family:Arial,Helvetica,sans-serif;color:#0f172a">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr><td align="center">
<table role="presentation" width="560" cellpadding="0" cellspacing="0" style="max-width:560px;background:#ffffff;border:1px solid #e2e8f0;border-radius:8px">
<tr><td style="padding:32px">
<h1 style="margin:0 0 16px;font-size:20px">You're invited to join {e_workspace}</h1>
<p style="margin:0 0 16px;font-size:15px;line-height:22px"><strong>{e_inviter}</strong> invited you to join <strong>{e_workspace}</strong> on Outly as <strong>{e_role}</strong>.</p>
<p style="margin:24px 0"><a href="{e_url}" style="display:inline-block;background:#4f46e5;color:#ffffff;text-decoration:none;font-weight:bold;padding:12px 20px;border-radius:6px">Accept invitation</a></p>
<p style="margin:0 0 8px;font-size:13px;color:#475569">This link expires in 7 days and can be used once. If the button doesn't work, copy this address into your browser:</p>
<p style="margin:0 0 16px;font-size:13px;word-break:break-all"><a href="{e_url}" style="color:#4f46e5">{e_url}</a></p>
<p style="margin:0;font-size:12px;color:#94a3b8">If you weren't expecting this, you can ignore this email.</p>
</td></tr></table>
</td></tr></table>
</body></html>"""

    return TransactionalEmailMessage(
        to_email=to_email,
        subject=subject,
        body_text=text,
        body_html=html,
        category="invitation",
    )
