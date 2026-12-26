"""Is any single audit action flooding audit_events? (I-105)

A loop that audits a no-op on every tick grows the table by gigabytes without
breaking anything, so nothing else reports it. The scheduler runs this hourly.
"""

from __future__ import annotations

import logging

from sqlalchemy import text
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

# shortcut: one limit for every action; make it per action once a workspace really
# sends this many emails a day (message.sent is audited per email).
AUDIT_ROWS_PER_DAY_LIMIT = 10_000


def find_noisy_audit_actions(
    session: Session, *, threshold: int = AUDIT_ROWS_PER_DAY_LIMIT
) -> list[tuple[str, int]] | None:
    """(action, rows) for each action with more than `threshold` rows in the last
    24 hours, most first. None when migration 0059 is not applied."""
    session.execute(text("RESET ROLE; SET LOCAL ROLE app_scheduler"))
    allowed = session.execute(
        text(
            "SELECT pg_catalog.has_column_privilege("
            "'app_scheduler', 'public.audit_events', 'recorded_at', 'SELECT')"
        )
    ).scalar()
    if not allowed:
        return None
    rows = session.execute(
        text(
            """
            SELECT action, count(*) FROM public.audit_events
            WHERE recorded_at > pg_catalog.transaction_timestamp() - interval '24 hours'
            GROUP BY action
            HAVING count(*) > :threshold
            ORDER BY count(*) DESC
            """
        ),
        {"threshold": threshold},
    ).all()
    return [(str(action), int(count)) for action, count in rows]


def log_noisy_audit_actions(
    session: Session, *, threshold: int = AUDIT_ROWS_PER_DAY_LIMIT
) -> int:
    noisy = find_noisy_audit_actions(session, threshold=threshold)
    if noisy is None:
        logger.warning("AUDIT_VOLUME_CHECK_SKIPPED reason=migration_0059_missing")
        return 0
    for action, count in noisy:
        logger.error(
            "AUDIT_VOLUME_HIGH action=%s rows_24h=%d limit=%d", action, count, threshold
        )
    return len(noisy)
