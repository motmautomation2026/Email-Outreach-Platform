"""I-96 (ADR-0027 D12, D5): a step test send copies only addresses typed in the
test dialog, and only when "Include CC/BCC in this test" is ticked. Never the
step's configuration or a lead's variables. No email is sent (recording fake).
"""
# ruff: noqa: F811 -- pytest fixtures imported by name
from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.core.errors import AppError
from tests.test_campaigns_step_test_send import (  # noqa: F401 -- fixtures
    _payload,
    _send,
    _service,
    _step,
    mailbox_repo,
    provider,
)


def _configured_step():
    return _step(email_cc_mode="REPLACE", email_cc=["boss@client.test", "{{email}}"], email_bcc=["x@client.test"])


def test_off_by_default_even_when_the_step_has_copies(mailbox_repo, provider) -> None:
    _send(_service(step=_configured_step()))
    envelope = provider.sent[0]
    assert envelope.cc_addresses == () and envelope.bcc_addresses == ()
    assert mailbox_repo.insert_test_message.call_args.kwargs["cc_addresses"] == []


def test_on_copies_only_the_typed_addresses(mailbox_repo, provider) -> None:
    payload = _payload(include_cc_bcc=True, test_cc=["me+cc@example.com"], test_bcc=["me+bcc@example.com"])
    _send(_service(step=_configured_step()), payload)
    envelope = provider.sent[0]
    assert envelope.cc_addresses == ("me+cc@example.com",)
    assert envelope.bcc_addresses == ("me+bcc@example.com",)
    kwargs = mailbox_repo.insert_test_message.call_args.kwargs
    assert kwargs["cc_addresses"] == ["me+cc@example.com"]
    assert kwargs["bcc_addresses"] == ["me+bcc@example.com"]


def test_typed_addresses_are_ignored_without_the_checkbox(mailbox_repo, provider) -> None:
    _send(_service(), _payload(test_cc=["me+cc@example.com"]))
    assert provider.sent[0].cc_addresses == ()


@pytest.mark.parametrize(
    "fields",
    [
        {"test_cc": ["{{email}}"]},
        {"test_cc": ["not-an-address"]},
        {"test_cc": ["qa@example.com"]},  # already the test recipient
        {"test_cc": ["sender@example.com"]},  # the sending mailbox
        {"test_cc": ["a@x.test"], "test_bcc": ["a@x.test"]},
    ],
)
def test_unusable_typed_addresses_are_refused(mailbox_repo, provider, fields) -> None:
    with pytest.raises(AppError) as exc:
        _send(_service(), _payload(include_cc_bcc=True, **fields))
    assert exc.value.status_code == 422
    assert provider.sent == []


def test_more_than_five_is_a_schema_error() -> None:
    with pytest.raises(ValidationError):
        _payload(include_cc_bcc=True, test_cc=[f"a{i}@x.test" for i in range(6)])


def test_a_suppressed_copy_is_refused(mailbox_repo, provider) -> None:
    mailbox_repo.is_address_suppressed.side_effect = [False, True]
    with pytest.raises(AppError) as exc:
        _send(_service(), _payload(include_cc_bcc=True, test_cc=["gone@example.com"]))
    assert exc.value.code == "suppressed_recipient"
    assert provider.sent == []


def test_gmail_bcc_refused_when_the_switch_is_off(mailbox_repo, provider, monkeypatch) -> None:
    monkeypatch.setattr(Settings.current(), "gmail_bcc_allowed", False)
    with pytest.raises(AppError) as exc:
        _send(_service(), _payload(include_cc_bcc=True, test_bcc=["me+bcc@example.com"]))
    assert exc.value.status_code == 422
    assert "Gmail" in exc.value.message
    assert provider.sent == []
    # CC alone is still fine.
    _send(_service(), _payload(include_cc_bcc=True, test_cc=["me+cc@example.com"]))
    assert provider.sent[0].cc_addresses == ("me+cc@example.com",)


def test_the_copies_are_part_of_the_idempotency_fingerprint(mailbox_repo, provider) -> None:
    _send(_service(), _payload(include_cc_bcc=True, test_cc=["one@example.com"]))
    _send(_service(), _payload(include_cc_bcc=True, test_cc=["two@example.com"]))
    hashes = [c.args[4] for c in mailbox_repo.ensure_command_receipt.call_args_list]
    assert hashes[0] != hashes[1]
