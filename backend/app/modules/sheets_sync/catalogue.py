"""Outly's sheet field catalogue, header normalization and auto-matching (ADR-0024 D5).

A mapping is `{sheet header: value}` where value is a catalogue field id,
`custom:<lead custom field key>`, TEAM (team-owned, never written) or None
(skipped, never written).
"""

from __future__ import annotations

import re

TEAM = "team"
DEFAULT_CAMPAIGN_HEADER = "OUTLY CAMPAIGN"

#: Outly field id -> default sheet header.
FIELDS: dict[str, str] = {
    "status": "STATUS",
    "email": "EMAIL",
    "full_name": "FULL NAME",
    "linkedin_url": "USER SOCIAL",
    "title": "JOB POSITION",
    "country": "COUNTRY",
    "location": "LOCATION",
    "company_industry": "INDUSTRY",
    "company": "COMPANY NAME",
    "company_website": "COMPANY URL",
    "company_linkedin_url": "SOCIAL LINK",
    "state": "STATE",
    "city": "CITY",
    "action_type": "ACTION TYPE",
    "source": "SOURCE",
    "first_sent_at": "EMAIL SENT DATE",
    "subject": "SUBJECT LINE",
    "opened": "OPENED",
    "clicked": "CLICKED",
    "replied": "REPLIED",
    "reply_excerpt": "REPLY SUMMARY",
    "last_activity_at": "LAST ACTIVITY DATE",
}

#: Columns the team owns by default; users may mark any other column team-owned.
DEFAULT_TEAM_HEADERS = (
    "COMMENTS",
    "FOLLOW-UP DATE",
    "EXECUTIVE",
    "DEAL VALUE (EST.)",
    "CUSTOMER REQUIREMENT",
    "QUAL STATUS",
    "QUAL REASON",
)

_CUSTOM_KEY = re.compile(r"^custom:[A-Za-z0-9_][A-Za-z0-9_ .-]{0,99}$")
_PARENS = re.compile(r"\([^)]*\)")
_NON_ALNUM = re.compile(r"[^A-Z0-9]")
_SHEET_URL = re.compile(r"/spreadsheets/d/([A-Za-z0-9_-]+)")
_SHEET_ID = re.compile(r"^[A-Za-z0-9_-]{20,128}$")


def normalize(header: str) -> str:
    """Case, spaces, punctuation and parenthesized parts such as "(EST.)" ignored."""
    return _NON_ALNUM.sub("", _PARENS.sub("", header.upper()))


_BY_NORMALIZED = {normalize(h): f for f, h in FIELDS.items()}
_TEAM_NORMALIZED = {normalize(h) for h in DEFAULT_TEAM_HEADERS}
_CAMPAIGN_NORMALIZED = {normalize(DEFAULT_CAMPAIGN_HEADER), "CAMPAIGN"}


def is_campaign_header(header: str) -> bool:
    return normalize(header) in _CAMPAIGN_NORMALIZED


def find_campaign_header(headers: list[str]) -> str | None:
    return next((h for h in headers if h.strip() and is_campaign_header(h)), None)


def suggest_mapping(headers: list[str]) -> dict[str, str | None]:
    """Auto-match every non-empty header (except the campaign column). Unmatched
    headers map to None ("unmapped"); a duplicate match keeps the first header."""
    mapping: dict[str, str | None] = {}
    used: set[str] = set()
    for header in headers:
        if not header.strip() or header in mapping or is_campaign_header(header):
            continue
        key = normalize(header)
        field = _BY_NORMALIZED.get(key)
        if field and field not in used:
            mapping[header] = field
            used.add(field)
        elif key in _TEAM_NORMALIZED:
            mapping[header] = TEAM
        else:
            mapping[header] = None
    return mapping


def is_valid_target(value: str | None) -> bool:
    return (
        value is None
        or value == TEAM
        or value in FIELDS
        or bool(_CUSTOM_KEY.match(value))
    )


def mapping_problems(mapping: dict[str, str | None]) -> list[str]:
    """Why a mapping cannot be saved; empty when it can."""
    problems = [
        f"unknown field for column {h!r}"
        for h, v in mapping.items()
        if not is_valid_target(v)
    ]
    written = [v for v in mapping.values() if v not in (None, TEAM)]
    if "email" not in written:
        problems.append("the EMAIL column must be mapped")
    dupes = sorted({v for v in written if written.count(v) > 1 and v is not None})
    problems += [f"field {d!r} is mapped to more than one column" for d in dupes]
    return problems


def column_letter(index: int) -> str:
    """0 -> A, 25 -> Z, 26 -> AA."""
    letters = ""
    index += 1
    while index:
        index, rem = divmod(index - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


def quote_tab(tab_name: str) -> str:
    return "'" + tab_name.replace("'", "''") + "'"


def parse_spreadsheet_id(value: str) -> str | None:
    """A full Sheets URL or a bare ID -> the ID, or None if it is neither."""
    value = value.strip()
    match = _SHEET_URL.search(value)
    candidate = match.group(1) if match else value
    return candidate if _SHEET_ID.match(candidate) else None


def short_campaign_id(campaign_id: object) -> str:
    return str(campaign_id).replace("-", "")[:8]


def campaign_cell(campaign_name: str, campaign_id: object) -> str:
    return f"{campaign_name} [{short_campaign_id(campaign_id)}]"
