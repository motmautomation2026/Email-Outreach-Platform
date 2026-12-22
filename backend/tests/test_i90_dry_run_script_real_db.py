"""I-90 dry-run script against a REAL PostgreSQL (pgserver): its reads work under
the real roles/RLS, in a READ ONLY transaction, and change nothing."""

# ruff: noqa: E402, E501, F811
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from tests.test_i90_dry_run_script import dry

pytest.importorskip("pgserver")

from tests.test_late_provider_result_real_db import (  # noqa: F401 (fixtures)
    RETRYABLE,
    finalize,
    recover,
    sending,
    session_factory,
    state,
    su,
    uri,
)


def test_load_rows_reads_under_real_roles_and_changes_nothing(session_factory, su) -> None:
    w, message, attempt = sending(su, expired=True)
    assert recover(session_factory, w) == 1
    finalize(session_factory, w, message, attempt, RETRYABLE)  # late: evidence only
    before = state(su, message, attempt)

    session = session_factory()
    try:
        rows = dry.load_rows(session, datetime.now(UTC) - timedelta(hours=1))
        assert session.execute(dry.text("SHOW transaction_read_only")).scalar() == "on"
    finally:
        session.rollback()
        session.close()

    row = next(r for r in rows if r.message_id == message)
    assert row.workspace_id == w.ws and row.attempt_id == str(attempt)
    assert row.late_evidence == "REJECTED"
    assert row.authorized_at is not None
    assert state(su, message, attempt) == before
