"""I-90: an error after the authorization commit must not leave the attempt
PREPARED. Recovery turns a PREPARED attempt into UNKNOWN_OUTCOME 30 s later, even
when the provider was never called or already accepted the email."""

# ruff: noqa: E501
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy.exc import OperationalError

from app.modules.mailboxes.providers.base import ProviderSendResult
from app.modules.mailboxes.providers.registry import ProviderRegistry
from tests.test_sending_service import _authorized_service, _ctx, _payload

DB_DOWN = OperationalError("SELECT 1", {}, Exception("server closed the connection"))


@pytest.fixture(autouse=True)
def _no_backoff():
    with patch("app.modules.sending.service.time.sleep"):
        yield
    ProviderRegistry.reset()


def _service(provider_result: ProviderSendResult | None = None):
    fake = MagicMock()
    fake.capabilities = frozenset()
    fake.send_message.return_value = provider_result or ProviderSendResult(
        status="ACCEPTED", provider_message_id="p-1"
    )
    ProviderRegistry.register("GMAIL", fake)
    ctx = _ctx()
    return ctx, _authorized_service(ctx), fake


def _execute(ctx, service):
    with patch("app.modules.sending.service.decrypt_credentials", return_value={"access_token": "x"}):
        return service.execute(_payload(workspace_id=ctx.workspace_id, message_id=ctx.message_id))


def test_a_db_error_writing_an_accepted_result_is_retried_not_stranded() -> None:
    ctx, service, fake = _service()
    service.repository.finalize_attempt_result.side_effect = [DB_DOWN, None]

    outcome = _execute(ctx, service)

    assert outcome.outcome == "SENT"
    fake.send_message.assert_called_once()
    assert service.repository.finalize_attempt_result.call_count == 2
    assert service.repository.finalize_attempt_result.call_args.kwargs["message_status"] == "SENT"


def test_an_error_before_the_provider_call_is_recorded_not_invoked_and_retried() -> None:
    ctx, service, fake = _service()
    service.repository.get_mailbox_connection.side_effect = DB_DOWN

    outcome = _execute(ctx, service)

    fake.send_message.assert_not_called()
    assert outcome.outcome == "RETRY_SCHEDULED"
    kwargs = service.repository.finalize_attempt_result.call_args.kwargs
    assert kwargs["evidence_state"] == "NOT_INVOKED"
    assert kwargs["message_status"] == "RETRY_SCHEDULED"
    assert kwargs["error_code"] == "pre_send_error"


def test_when_the_db_stays_down_the_error_is_raised_for_recovery() -> None:
    ctx, service, fake = _service()
    service.repository.get_mailbox_connection.side_effect = DB_DOWN
    service.repository.finalize_attempt_result.side_effect = DB_DOWN

    with pytest.raises(OperationalError):
        _execute(ctx, service)

    fake.send_message.assert_not_called()
    assert service.repository.finalize_attempt_result.call_count == 3
