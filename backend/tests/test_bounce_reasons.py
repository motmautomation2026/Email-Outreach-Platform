# ruff: noqa: E501 -- one table row per line.
"""Which bounces speak against the list (I-102)."""

from __future__ import annotations

import pytest

from app.modules.safety.bounce_reasons import (
    BounceCategory as C,
)
from app.modules.safety.bounce_reasons import (
    classify_bounce,
    counts_toward_hold,
    tally,
    top_reasons,
)
from app.modules.safety.evaluator import hold_numbers, hold_reason


@pytest.mark.parametrize(
    ("bounce_type", "code", "detail", "category", "counted"),
    [
        # The list is bad, or we are blocked: counted.
        ("HARD", "5.1.1", "550 5.1.1 user unknown", C.INVALID_ADDRESS, True),
        ("HARD", "5.1.10", "RecipientNotFound", C.INVALID_ADDRESS, True),
        ("HARD", "5.4.1", "Recipient address rejected: Access denied", C.INVALID_ADDRESS, True),
        ("HARD", "5.4.4", None, C.INVALID_ADDRESS, True),
        ("HARD", "5.0.0", "The domain example.com does not exist", C.INVALID_ADDRESS, True),
        ("HARD", "5.7.1", "Message blocked due to spam content", C.POLICY, True),
        ("HARD", "5.7.1", "blocked by the group policy of example.com", C.POLICY, True),
        ("HARD", "5.0.0", "poor sender reputation", C.POLICY, True),
        ("HARD", "5.3.0", "rejected", C.OTHER, True),
        ("HARD", None, None, C.OTHER, True),
        ("UNKNOWN", None, None, C.OTHER, True),
        # The word "group" in an address, a host or a company name means nothing.
        ("HARD", "5.1.1", "sales@the-group.com user unknown", C.INVALID_ADDRESS, True),
        ("HARD", "5.0.0", "mx.the-group.com: Acme Group mail gateway: no such user", C.INVALID_ADDRESS, True),
        # The recipient's own setup, or temporary: not counted.
        ("HARD", "5.4.14", "Hop count exceeded - possible mail loop", C.MAIL_LOOP, False),
        ("HARD", "5.0.0", "554 5.4.14 Hop count exceeded", C.MAIL_LOOP, False),
        ("HARD", "5.4.0", "Error: too many hops", C.MAIL_LOOP, False),
        ("HARD", "5.7.133", "RESOLVER.RST.SenderNotAuthenticatedForGroup", C.GROUP_RESTRICTED, False),
        ("HARD", "5.7.193", None, C.GROUP_RESTRICTED, False),
        ("HARD", "5.7.1", "you may not have permission to post messages to the group", C.GROUP_RESTRICTED, False),
        ("SOFT", "4.2.2", "mailbox full", C.SOFT, False),
        ("SOFT", "5.2.2", "over quota", C.SOFT, False),
    ],
)  # fmt: skip
def test_classification(bounce_type, code, detail, category, counted) -> None:
    got = classify_bounce(bounce_type, code, detail)
    assert got == category
    assert counts_toward_hold(got) is counted


def test_top_reasons_are_the_most_frequent_and_carry_no_address() -> None:
    rows = [
        {"bounce_type": None, "bounce_code": None, "detail": None, "n": 90},
        {"bounce_type": "HARD", "bounce_code": "5.1.1", "detail": "a@x.test unknown", "n": 3},
        {"bounce_type": "HARD", "bounce_code": "5.1.1", "detail": "b@x.test unknown", "n": 2},
        {"bounce_type": "HARD", "bounce_code": "5.7.1", "detail": "blocked", "n": 4},
        {"bounce_type": "SOFT", "bounce_code": "4.2.2", "detail": None, "n": 1},
    ]  # fmt: skip
    reasons = top_reasons(tally(rows), limit=2)
    assert [(r.label, r.count) for r in reasons] == [
        ("Address or domain doesn't exist", 5),
        ("Blocked by policy or reputation", 4),
    ]


def test_the_numbers_of_a_hold_are_read_back_from_its_reason() -> None:
    assert hold_numbers(hold_reason(6, 22, 27.27, 30.0)) == (27.27, 6, 22)
    assert hold_numbers("Paused by support") is None
