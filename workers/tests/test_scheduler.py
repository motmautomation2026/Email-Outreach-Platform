from __future__ import annotations

from app.core.config import Settings

from workers.scheduler import SchedulerRuntime


def test_scheduler_run_once_does_not_schedule_product_work() -> None:
    scheduler = SchedulerRuntime(Settings())

    scheduler.run_once()

    assert not scheduler.stopped.is_set()


def test_scheduler_stop_sets_shutdown_event() -> None:
    scheduler = SchedulerRuntime(Settings())

    scheduler.stop()

    assert scheduler.stopped.is_set()


def test_scheduler_ensures_sync_states_before_dispatching_reply_sync() -> None:
    """Root cause of "replies are never detected": a mailbox with no sync-state
    row is never dispatched. Every tick must make sure connected mailboxes have
    one (idempotent), and only when reply sync is enabled."""
    from contextlib import contextmanager
    from unittest.mock import MagicMock, patch

    calls: list[str] = []

    @contextmanager
    def fake_scope(settings):  # type: ignore[no-untyped-def]
        yield MagicMock()

    class FakeService:
        def __init__(self, session):  # type: ignore[no-untyped-def]
            pass

        def ensure_sync_states(self) -> int:
            calls.append("ensure")
            return 2

        def recover_stale_leases(self) -> int:
            return 0

    class FakeRepo:
        def __init__(self, session):  # type: ignore[no-untyped-def]
            pass

        def claim_due_sync_states(self, **kwargs):  # type: ignore[no-untyped-def]
            calls.append("claim")
            return []

    enabled = Settings().model_copy(update={"reply_sync_enabled": True})
    disabled = Settings().model_copy(update={"reply_sync_enabled": False})
    with (
        patch("workers.scheduler.session_scope", fake_scope),
        patch("app.modules.replies.service.ReplySyncService", FakeService),
        patch("app.modules.replies.repository.ReplyRepository", FakeRepo),
    ):
        SchedulerRuntime(enabled).run_once()
        assert calls.index("ensure") < calls.index("claim")

        calls.clear()
        SchedulerRuntime(disabled).run_once()
        assert "ensure" not in calls and "claim" not in calls


def test_a_stale_sync_is_logged_with_its_facts_every_five_minutes(caplog) -> None:  # type: ignore[no-untyped-def]
    from contextlib import contextmanager
    from unittest.mock import MagicMock, patch

    @contextmanager
    def fake_scope(settings):  # type: ignore[no-untyped-def]
        yield MagicMock()

    row = {"workspace_id": "ws-1", "mailbox_id": "mb-1", "status": "LAGGING", "last_complete_at": None, "failure_count": 3}
    runtime = SchedulerRuntime(Settings())
    with (
        patch("workers.scheduler.session_scope", fake_scope),
        patch("workers.scheduler.time.monotonic") as clock,
        patch("app.modules.replies.repository.ReplyRepository.find_stale_syncs", return_value=[row]) as find,
        caplog.at_level("ERROR"),
    ):
        for now in (1000.0, 1299.0, 1300.0):
            clock.return_value = now
            runtime._report_stale_syncs()
        assert find.call_count == 2
    # The JSON log drops `extra`, so the facts must be in the text (I-110).
    assert caplog.messages[0] == "SYNC_STALE workspace=ws-1 mailbox=mb-1 status=LAGGING last_complete_at=never failures=3"


def test_audit_volume_is_checked_once_an_hour_not_every_tick() -> None:
    from contextlib import contextmanager
    from unittest.mock import MagicMock, patch

    @contextmanager
    def fake_scope(settings):  # type: ignore[no-untyped-def]
        yield MagicMock()

    runtime = SchedulerRuntime(Settings())
    with (
        patch("workers.scheduler.session_scope", fake_scope),
        patch("workers.scheduler.time.monotonic") as clock,
        patch("app.core.audit_volume.log_noisy_audit_actions") as check,
    ):
        for now in (1000.0, 1005.0, 4599.0):
            clock.return_value = now
            runtime._check_audit_volume()
        assert check.call_count == 1
        clock.return_value = 4600.0
        runtime._check_audit_volume()
        assert check.call_count == 2
