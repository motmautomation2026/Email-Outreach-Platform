"""Deliverability thresholds, in one place.

A mailbox's rolling health check warns at these numbers. The automatic bounce hold
has its own, configurable limit (SAFETY_AUTO_HOLD_*, core/config.py), needs a larger
sample and leaves out some bounces (bounce_reasons.py). Both are a share of emails;
the bounce rate people see is a share of leads (docs/product/METRICS.md).
"""

from __future__ import annotations

from typing import Literal

# Bounce rate (% of emails sent), judged only once enough have been sent for the
# rate to mean something.
BOUNCE_WARNING_PERCENT = 2.0
BOUNCE_CRITICAL_PERCENT = 5.0
BOUNCE_MIN_SENDS = 20

Level = Literal["CRITICAL", "WARNING"]


def rate_percent(count: int, sent: int) -> float:
    """`count` as a percentage of `sent`, to two decimals (0.0 if none sent)."""
    return round((count / sent) * 100, 2) if sent > 0 else 0.0


def bounce_level(bounce_rate_percent: float, sent: int) -> Level | None:
    """CRITICAL above 5%, WARNING above 2%, once at least 20 emails were sent."""
    if sent < BOUNCE_MIN_SENDS:
        return None
    if bounce_rate_percent > BOUNCE_CRITICAL_PERCENT:
        return "CRITICAL"
    if bounce_rate_percent > BOUNCE_WARNING_PERCENT:
        return "WARNING"
    return None
