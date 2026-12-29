"""What a bounce says went wrong, and whether it speaks about the list we sent to.

One classifier for the automatic hold (which bounces count), the hold details and
the campaign bounce statistics (the top reasons). It reads only what the bounce
notification reported: its type, its RFC 3463 status code and its diagnostic text.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Mapping
from enum import StrEnum
from typing import Any

from pydantic import BaseModel


class BounceCategory(StrEnum):
    INVALID_ADDRESS = "Address or domain doesn't exist"
    POLICY = "Blocked by policy or reputation"
    MAIL_LOOP = "Mail loop on the recipient's side"
    GROUP_RESTRICTED = "Group doesn't accept outside senders"
    SOFT = "Temporary problem (soft bounce)"
    OTHER = "Other rejection"


# The recipient's own mail setup, or a temporary failure: no evidence that the list
# is bad, so the automatic hold ignores them (I-102).
_NOT_COUNTED = {
    BounceCategory.MAIL_LOOP,
    BounceCategory.GROUP_RESTRICTED,
    BounceCategory.SOFT,
}

_CODE = re.compile(r"(?<![\d.])5\.\d{1,3}\.\d{1,3}(?![\d.])")
# Addresses and host names can contain any word ("sales@the-group.com").
_ADDRESS_OR_HOST = re.compile(r"\S*@\S+|\b[\w-]+(?:\.[\w-]+)+\b")
_LOOP_CODES = {"5.4.6", "5.4.14"}
_LOOP_TEXT = re.compile(r"hop count|too many hops|mail loop|routing loop")
_GROUP_CODES = {"5.7.133", "5.7.193"}
# A company called "X Group" or a "group policy" block is not a restricted group.
_GROUP_TEXT = re.compile(
    r"\b(?:the|this|distribution|security|mail) groups?\b(?! polic)"
    r"|\bgroups? (?:you|only|members|restrict)"
)
_INVALID_CODES = re.compile(r"5\.1\.(?:0|1|2|3|6|10)|5\.4\.(?:1|4|310)")
_INVALID_TEXT = re.compile(
    r"(?:not|n't) exist|(?:user|recipient|mailbox|address|domain|host) (?:is )?"
    r"(?:unknown|not found|unavailable)|unknown (?:user|recipient)|no such"
    r"|invalid (?:recipient|mailbox|address)|unrouteable|(?:not|n't) be found"
)
_POLICY_TEXT = re.compile(
    r"spam|block|blacklist|reputation|polic|denied|spf|dkim|dmarc"
)


def classify_bounce(
    bounce_type: str, code: str | None, detail: str | None
) -> BounceCategory:
    if bounce_type == "SOFT":
        return BounceCategory.SOFT
    raw = " ".join((detail or "").lower().split())
    words = _ADDRESS_OR_HOST.sub(" ", raw)
    codes = {*([code] if code else []), *_CODE.findall(raw)}
    if codes & _LOOP_CODES or _LOOP_TEXT.search(words):
        return BounceCategory.MAIL_LOOP
    if codes & _GROUP_CODES:
        return BounceCategory.GROUP_RESTRICTED
    if any(_INVALID_CODES.fullmatch(c) for c in codes):
        return BounceCategory.INVALID_ADDRESS
    if _GROUP_TEXT.search(words):
        return BounceCategory.GROUP_RESTRICTED
    if any(c.startswith("5.7.") for c in codes):
        return BounceCategory.POLICY
    if _INVALID_TEXT.search(words):
        return BounceCategory.INVALID_ADDRESS
    if _POLICY_TEXT.search(words):
        return BounceCategory.POLICY
    return BounceCategory.OTHER


_FULL = re.compile(
    r"\b[45]\.2\.2\b|mailbox (?:is )?full|over ?quota|quota exceeded|out of storage"
)
_NO_MAIL_SERVER_CODES = {"5.1.2", "5.4.4", "5.4.310"}
_NO_MAIL_SERVER_TEXT = re.compile(
    r"null mx|no mx|nxdomain|(?:domain|host) (?:is )?(?:unknown|not found"
    r"|does not exist|doesn't exist)"
)
_BASIC_CODE = re.compile(r"(?:^|;)\s*([45]\d\d)\b")
_DESCRIPTIONS = {
    BounceCategory.INVALID_ADDRESS: "Address does not exist",
    BounceCategory.POLICY: "Rejected by recipient policy",
    BounceCategory.MAIL_LOOP: "Mail loop on the recipient's side",
    BounceCategory.GROUP_RESTRICTED: "Group does not accept outside senders",
    BounceCategory.SOFT: "Temporary delivery problem",
    BounceCategory.OTHER: "Rejected by the recipient's server",
}


def describe_bounce(bounce_type: str, code: str | None, detail: str | None) -> str:
    """One bounce in plain words with its SMTP code, never the diagnostic text itself:
    that can name the recipient."""
    words = _ADDRESS_OR_HOST.sub(" ", " ".join((detail or "").lower().split()))
    category = classify_bounce(bounce_type, code, detail)
    reason = _DESCRIPTIONS[category]
    if _FULL.search(f"{code or ''} {(detail or '').lower()}"):
        reason = "Mailbox full"
    elif category in (BounceCategory.INVALID_ADDRESS, BounceCategory.OTHER) and (
        code in _NO_MAIL_SERVER_CODES or _NO_MAIL_SERVER_TEXT.search(words)
    ):
        reason = "Domain has no mail server"
    basic = _BASIC_CODE.search(detail or "")
    codes = dict.fromkeys(c for c in (basic and basic[1], code) if c)
    return f"{reason} ({' '.join(codes)})" if codes else reason


def counts_toward_hold(category: BounceCategory) -> bool:
    return category not in _NOT_COUNTED


class BounceReason(BaseModel):
    label: str
    count: int


def tally(rows: Iterable[Mapping[str, Any]]) -> Counter[BounceCategory]:
    """Bounces per category, from rows of (bounce_type, bounce_code, detail, n).
    Rows without a bounce_type are emails that did not bounce."""
    counts: Counter[BounceCategory] = Counter()
    for row in rows:
        if row["bounce_type"] is not None:
            category = classify_bounce(
                row["bounce_type"], row["bounce_code"], row["detail"]
            )
            counts[category] += int(row["n"])
    return counts


def top_reasons(counts: Counter[BounceCategory], limit: int = 3) -> list[BounceReason]:
    return [
        BounceReason(label=category.value, count=n)
        for category, n in counts.most_common(limit)
    ]
