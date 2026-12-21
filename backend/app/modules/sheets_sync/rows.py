"""Pure row builder: one lead's Outly facts -> sheet cell values (ADR-0024)."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

#: Forward-only STATUS vocabulary, lowest to highest (D6).
STATUS_ORDER = ("Sent", "Opened", "Bounced", "Unsubscribed", "Replied")
_STATUS_RANK = {s.lower(): i for i, s in enumerate(STATUS_ORDER)}
REPLY_EXCERPT_CHARS = 300
#: Fields written as real date cells. Lead custom fields are untyped, so always text.
DATE_FIELDS = frozenset({"first_sent_at", "last_activity_at"})
_SHEETS_EPOCH = date(1899, 12, 30)

#: A cell value: text (written RAW) or a real date.
CellValue = str | date


def date_serial(value: date) -> int:
    """Google Sheets' serial number: days since 1899-12-30."""
    return (value - _SHEETS_EPOCH).days


def status_rank(value: str) -> int | None:
    """Rank of a STATUS cell, or None if it is not Outly's vocabulary."""
    return _STATUS_RANK.get(value.strip().lower())


@dataclass(frozen=True)
class LeadFacts:
    email: str
    first_sent_at: datetime
    first_name: str | None = None
    last_name: str | None = None
    title: str | None = None
    company: str | None = None
    linkedin_url: str | None = None
    country: str | None = None
    state: str | None = None
    city: str | None = None
    company_industry: str | None = None
    company_website: str | None = None
    company_linkedin_url: str | None = None
    custom_fields: dict[str, Any] = field(default_factory=dict)
    subject: str | None = None
    opened: bool = False
    bounced: bool = False
    unsubscribed: bool = False
    replied: bool = False
    reply_excerpt: str | None = None
    last_activity_at: datetime | None = None


def _status(f: LeadFacts) -> str:
    if f.replied:
        return "Replied"
    if f.unsubscribed:
        return "Unsubscribed"
    if f.bounced:
        return "Bounced"
    return "Opened" if f.opened else "Sent"


def _join(*parts: str | None) -> str:
    return ", ".join(p.strip() for p in parts if p and p.strip())


def _date(value: datetime | None, tz: ZoneInfo) -> CellValue:
    return value.astimezone(tz).date() if value else ""


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def field_value(f: LeadFacts, target: str, tz: ZoneInfo) -> CellValue:
    """The cell value for one catalogue field id or `custom:<key>`."""
    if target.startswith("custom:"):
        return _text(f.custom_fields.get(target[len("custom:") :]))
    match target:
        case "status":
            return _status(f)
        case "email":
            return f.email
        case "full_name":
            return " ".join(p for p in (_text(f.first_name), _text(f.last_name)) if p)
        case "location":
            return _join(f.city, f.state)
        case "action_type":
            return "Email Sent"
        case "source":
            return "Email Outreach"
        case "first_sent_at":
            return _date(f.first_sent_at, tz)
        case "last_activity_at":
            return _date(f.last_activity_at, tz)
        case "opened":
            return "Yes" if f.opened else "No"
        case "replied":
            return "Yes" if f.replied else "No"
        case "clicked":
            return ""  # Outly has no click tracking
        case "reply_excerpt":
            return _text(f.reply_excerpt)[:REPLY_EXCERPT_CHARS]
        case _:
            return _text(getattr(f, target))


def build_row(
    f: LeadFacts, targets: Iterable[str], tz: ZoneInfo
) -> dict[str, CellValue]:
    return {t: field_value(f, t, tz) for t in targets}
