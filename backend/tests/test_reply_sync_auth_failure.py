"""I-80: an auth failure during reply sync parks the mailbox for reconnect,
notifies its managers once and stops retrying; replies to Send-test emails are
kept as unlinked and never touch a sequence. Mocked repository, no database."""

# ruff: noqa: E501
from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

from app.core.errors import AppError
from app.modules.mailboxes.providers.base import (
    EmailProvider,
    ProviderCapability,
    ProviderInboundMessage,
    SyncPageResult,
)
from app.modules.replies.service import ReplySyncService

WS = uuid.uuid4()
MB = uuid.uuid4()


def _service(*, expires_in: timedelta = timedelta(hours=1)) -> tuple[ReplySyncService, MagicMock]:
    provider = MagicMock(spec=EmailProvider)
    provider.capabilities = {ProviderCapability.REPLY_SYNC, ProviderCapability.CREDENTIAL_REFRESH}
    service = ReplySyncService(MagicMock(), providers={"GMAIL": provider})
    repo = MagicMock()
    service.repository = repo
    repo.get_mailbox_for_sync.return_value = {
        "id": MB,
        "workspace_id": WS,
        "provider": "GMAIL",
        "connection_state": "CONNECTED",
        "current_connection_generation": 7,
        "original_address": "rep@outreach.com",
    }
    state = {"id": uuid.uuid4(), "connection_generation": 7, "status": "CURRENT", "cursor_data": None, "failure_count": 3}
    repo.ensure_sync_state.return_value = state
    repo.acquire_sync_lease.return_value = state
    repo.get_mailbox_connection.return_value = {
        "credential_ciphertext": b"x",
        "nonce": b"n",
        "encryption_key_id": "v1",
        "protected_config": None,
        "granted_scopes": ["https://www.googleapis.com/auth/gmail.readonly"],
        "expires_at": datetime.now(UTC) + expires_in,
    }
    return service, provider


def _sync(service: ReplySyncService):
    creds = {"access_token": "t", "refresh_token": "r"}
    with patch("app.modules.replies.service.decrypt_credentials", return_value=creds):
        return service.sync_mailbox(workspace_id=WS, mailbox_id=MB)


def _revoked() -> AppError:
    return AppError("auth_failure", "Gmail authorization has expired or been revoked.", status_code=422)


def test_revoked_refresh_token_requires_reconnect_notifies_managers_once_and_stops_retrying() -> None:
    service, provider = _service(expires_in=timedelta(minutes=1))  # forces a refresh
    provider.refresh_token.side_effect = _revoked()
    repo = service.repository
    repo.mark_mailbox_reconnect_required.return_value = True
    event_id = uuid.uuid4()
    repo.record_reconnect_required_event.return_value = event_id
    managers = [uuid.uuid4(), uuid.uuid4()]
    repo.list_mailbox_manager_user_ids.return_value = managers

    with patch("app.modules.replies.service.NotificationService") as notifications:
        result = _sync(service)

    assert result.status == "RECONNECT_REQUIRED"
    repo.mark_mailbox_reconnect_required.assert_called_once_with(workspace_id=WS, mailbox_id=MB, generation=7)
    repo.mark_sync_unavailable.assert_called_once_with(workspace_id=WS, mailbox_id=MB)
    calls = notifications.return_value.create_notification.call_args_list
    assert [c.kwargs["recipient_user_id"] for c in calls] == managers
    assert all(c.kwargs["source_event_id"] == event_id for c in calls)
    assert calls[0].kwargs["summary"] == "Mailbox rep@outreach.com needs reconnecting. Replies can't be read."
    assert calls[0].kwargs["resource_link"] == f"/app/mailboxes/{MB}"
    # Parked, not rescheduled with backoff: no retry loop.
    repo.release_sync_lease.assert_not_called()
    provider.sync_inbound_messages.assert_not_called()


def test_a_401_during_sync_uses_the_rotated_generation() -> None:
    service, provider = _service(expires_in=timedelta(minutes=1))
    refreshed = MagicMock(access_token="new", refresh_token=None, token_type="Bearer", expires_in=3600, granted_scopes=[])
    provider.refresh_token.return_value = refreshed
    provider.sync_inbound_messages.side_effect = _revoked()
    repo = service.repository
    repo.mark_mailbox_reconnect_required.return_value = True
    repo.record_reconnect_required_event.return_value = None  # already notified for this generation

    with (
        patch("app.modules.replies.service.encrypt_credentials", return_value=(b"c", "v1", b"n")),
        patch("app.modules.replies.service.NotificationService") as notifications,
    ):
        result = _sync(service)

    assert result.status == "RECONNECT_REQUIRED"
    repo.mark_mailbox_reconnect_required.assert_called_once_with(workspace_id=WS, mailbox_id=MB, generation=8)
    notifications.return_value.create_notification.assert_not_called()  # one notification per incident


def test_connection_changed_meanwhile_falls_back_to_a_normal_retry() -> None:
    service, provider = _service()
    provider.sync_inbound_messages.side_effect = _revoked()
    service.repository.mark_mailbox_reconnect_required.return_value = False  # reconnected concurrently

    result = _sync(service)

    assert result.status == "ERROR"
    service.repository.mark_sync_unavailable.assert_not_called()
    assert service.repository.release_sync_lease.call_args.kwargs["failure"] is True


def test_a_403_is_not_treated_as_revoked_authorization() -> None:
    # A Gmail 403 can be a quota error; only auth_failure may park the mailbox.
    service, provider = _service()
    provider.sync_inbound_messages.side_effect = AppError("insufficient_scope", "denied", status_code=403)

    result = _sync(service)

    assert result.status == "ERROR"
    service.repository.mark_mailbox_reconnect_required.assert_not_called()


def test_reply_to_a_send_test_email_is_kept_unlinked_and_stops_nothing() -> None:
    service, provider = _service()
    repo = service.repository
    repo.load_outbound_candidates.return_value = []
    repo.references_controlled_test.return_value = True
    repo.find_or_create_conversation.return_value = uuid.uuid4()
    repo.insert_inbound_message.return_value = (uuid.uuid4(), False)
    repo.resolve_resync_holds.return_value = 0
    repo.find_unresolved_inbound_messages.return_value = []
    provider.sync_inbound_messages.return_value = SyncPageResult(
        messages=[
            ProviderInboundMessage(
                provider_message_id="in-1",
                provider_thread_id="th-1",
                rfc_message_id="<r1@me.example>",
                in_reply_to="<test-abc@outreach.com>",
                references=["<test-abc@outreach.com>"],
                from_address="me@me.example",
                to_addresses=["rep@outreach.com"],
                subject="Re: Test Email",
                body_text="Looks good",
                body_html=None,
                received_at=datetime.now(UTC),
            )
        ],
        has_more=False,
        next_cursor="c2",
    )

    result = _sync(service)

    assert result.status == "CURRENT" and result.messages_persisted == 1 and result.replies_unresolved == 1
    assert repo.insert_inbound_message.call_args.kwargs["association_status"] == "UNRESOLVED"
    repo.record_reply_outcome_and_stop_campaign.assert_not_called()
    repo.insert_outreach_link.assert_not_called()
