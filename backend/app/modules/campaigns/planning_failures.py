"""How a failed planning chunk is classified and described (ADR-0026 §2).

Transient database trouble (pooler out of client slots, a dropped connection, a
lock or statement timeout, a serialization failure) is retried with backoff; any
other error fails the job at once. The reason stored on the job is shown to users,
so it never carries SQL, values or secrets; the traceback goes to the logs.
"""

from __future__ import annotations

from app.core.errors import AppError
from app.core.middleware import is_transient_database_failure

TRANSIENT_RETRIES = 3
_BACKOFF_SECONDS = (5, 15, 45)
DATABASE_BUSY_REASON = f"Database busy, retried {TRANSIENT_RETRIES} times"

# What the user sees as the failed step.
STEP_LABELS = {
    "CAPTURE": "Checking the selected leads",
    "ENROLL": "Enrolling leads",
    "RENDER": "Preparing the first emails",
}


def should_retry(exc: BaseException, attempt: int) -> bool:
    """`attempt` counts the retries already made for this chunk."""
    return is_transient_database_failure(exc) and attempt < TRANSIENT_RETRIES


def retry_countdown(attempt: int) -> int:
    return _BACKOFF_SECONDS[min(attempt, len(_BACKOFF_SECONDS) - 1)]


def failure_reason(exc: BaseException, *, phase: str, reference: str | None) -> str:
    if isinstance(exc, AppError):
        return exc.message
    if is_transient_database_failure(exc):
        return DATABASE_BUSY_REASON
    step = STEP_LABELS.get(phase, "Preparing the campaign")
    ref = f" Reference {reference}." if reference else ""
    diag = getattr(getattr(exc, "orig", None), "diag", None)
    constraint = getattr(diag, "constraint_name", None)
    if constraint:
        return f"{step} failed: a database rule ({constraint}) rejected it.{ref}"
    return f"{step} failed because of an internal error.{ref}"
