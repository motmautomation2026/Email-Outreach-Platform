"""ADR-0022 D1/D2: the Resend adapter, against httpx.MockTransport only.

No test here reaches the network or sends an email."""

# ruff: noqa: E501

from __future__ import annotations

import json
import logging
from types import SimpleNamespace

import httpx
import pytest
from pydantic import SecretStr

from app.modules.notifications import transports
from app.modules.notifications.transports import (
    DeliveryResult,
    PlatformTransactionalEmailTransport,
    ResendEmailProvider,
    TransactionalEmailMessage,
    build_transactional_email_provider,
    transactional_email_config_warning,
)

API_KEY = "re_test_SECRET_KEY_123"
TOKEN_URL = "https://app.example.com/auth/accept-invite?token=SECRET_TOKEN_abc"


def _message() -> TransactionalEmailMessage:
    return TransactionalEmailMessage(
        to_email="invitee@example.com",
        subject="Ann invited you to join Acme on Outly",
        body_text=f"Accept: {TOKEN_URL}",
        body_html=f'<a href="{TOKEN_URL}">Accept invitation</a>',
        category="invitation",
    )


def _provider(handler, reply_to: str | None = None) -> ResendEmailProvider:
    return ResendEmailProvider(
        api_key=API_KEY,
        from_address="Outly <invites@notify.example.com>",
        reply_to=reply_to,
        transport=httpx.MockTransport(handler),
    )


def test_posts_to_resend_with_auth_idempotency_and_body():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"id": "email-1"})

    result = _provider(handler, reply_to="support@example.com").send(
        _message(), idempotency_key="invitation:inv-1"
    )

    assert result == DeliveryResult(status="sent", http_status=200)
    (req,) = seen
    assert req.method == "POST"
    assert str(req.url) == "https://api.resend.com/emails"
    assert req.headers["Authorization"] == f"Bearer {API_KEY}"
    assert req.headers["Idempotency-Key"] == "invitation:inv-1"
    body = json.loads(req.content)
    assert body == {
        "from": "Outly <invites@notify.example.com>",
        "to": ["invitee@example.com"],
        "subject": "Ann invited you to join Acme on Outly",
        "text": f"Accept: {TOKEN_URL}",
        "html": f'<a href="{TOKEN_URL}">Accept invitation</a>',
        "reply_to": "support@example.com",
    }


def test_reply_to_is_omitted_when_not_configured():
    seen: list[httpx.Request] = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"id": "email-1"})

    _provider(handler).send(_message(), idempotency_key="invitation:inv-1")
    assert "reply_to" not in json.loads(seen[0].content)


def test_uses_short_timeouts():
    provider = _provider(lambda r: httpx.Response(200))
    assert provider.timeout.connect == 3.0
    assert provider.timeout.read == 10.0


@pytest.mark.parametrize(
    ("exc", "category"),
    [
        (httpx.ConnectTimeout("slow"), "timeout"),
        (httpx.ReadTimeout("slow"), "timeout"),
        (httpx.ConnectError("refused"), "network"),
    ],
)
def test_transport_errors_are_failed_not_raised(exc, category):
    def handler(request):
        raise exc

    result = _provider(handler).send(_message(), idempotency_key="invitation:inv-1")
    assert result == DeliveryResult(status="failed", error_category=category)


@pytest.mark.parametrize(
    ("status", "category"),
    [
        (401, "auth"),
        (403, "auth"),
        (429, "rate_limited"),
        (400, "rejected"),
        (409, "rejected"),
        (422, "rejected"),
        (500, "server_error"),
        (503, "server_error"),
    ],
)
def test_http_status_mapping(status, category):
    result = _provider(lambda r: httpx.Response(status, json={"message": "x"})).send(
        _message(), idempotency_key="invitation:inv-1"
    )
    assert result == DeliveryResult(
        status="failed", error_category=category, http_status=status
    )


def test_exactly_one_attempt_on_failure():
    calls: list[int] = []

    def handler(request):
        calls.append(1)
        return httpx.Response(503)

    _provider(handler).send(_message(), idempotency_key="invitation:inv-1")
    assert len(calls) == 1


@pytest.mark.parametrize("status", [200, 401, 500])
def test_never_logs_key_token_url_recipient_or_body(caplog, status):
    def handler(request):
        # A provider error body that echoes the request must not reach the logs.
        return httpx.Response(status, text=f"echo {API_KEY} {TOKEN_URL}")

    with caplog.at_level(logging.DEBUG):
        _provider(handler).send(_message(), idempotency_key="invitation:inv-1")
        _provider(lambda r: (_ for _ in ()).throw(httpx.ReadTimeout("t"))).send(
            _message(), idempotency_key="invitation:inv-1"
        )

    dumped = " ".join(str(r.__dict__) for r in caplog.records)
    for secret in (API_KEY, "SECRET_TOKEN_abc", "invitee@example.com", "Accept invitation"):
        assert secret not in dumped


def _settings(**overrides) -> SimpleNamespace:
    base = {
        "transactional_email_provider": "none",
        "resend_api_key": SecretStr(""),
        "transactional_email_from": "",
        "transactional_email_reply_to": "",
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def test_default_provider_is_the_none_stub():
    provider = build_transactional_email_provider(_settings())
    assert isinstance(provider, PlatformTransactionalEmailTransport)
    assert provider.send(_message(), idempotency_key="k").status == "not_configured"
    assert transactional_email_config_warning(_settings()) is None


def test_resend_with_key_and_from_builds_the_adapter():
    s = _settings(
        transactional_email_provider="resend",
        resend_api_key=SecretStr(API_KEY),
        transactional_email_from="Outly <invites@notify.example.com>",
        transactional_email_reply_to="support@example.com",
    )
    provider = build_transactional_email_provider(s)
    assert isinstance(provider, ResendEmailProvider)
    assert provider.reply_to == "support@example.com"
    assert transactional_email_config_warning(s) is None


@pytest.mark.parametrize(
    "overrides",
    [
        {"transactional_email_provider": "resend"},
        {
            "transactional_email_provider": "resend",
            "resend_api_key": SecretStr(API_KEY),
        },
        {
            "transactional_email_provider": "resend",
            "transactional_email_from": "Outly <invites@notify.example.com>",
        },
        {"transactional_email_provider": "sendgrid"},
    ],
)
def test_incomplete_or_unknown_config_degrades_to_not_configured(overrides):
    s = _settings(**overrides)
    assert isinstance(build_transactional_email_provider(s), PlatformTransactionalEmailTransport)
    warning = transactional_email_config_warning(s)
    assert warning is not None
    assert API_KEY not in warning


def test_startup_logs_one_warning_for_incomplete_resend_config(monkeypatch):
    # configure_logging replaces the root handlers (so caplog sees nothing);
    # record the app logger's warnings directly instead.
    from fastapi.testclient import TestClient

    from app import main as main_module
    from app.core.config import Settings

    warnings: list[str] = []
    monkeypatch.setattr(main_module.logger, "warning", lambda msg, *a, **k: warnings.append(msg))
    settings = Settings.current().model_copy(
        update={"transactional_email_provider": "resend", "resend_api_key": SecretStr("")}
    )
    with TestClient(main_module.create_app(settings)):
        pass
    hits = [w for w in warnings if "TRANSACTIONAL_EMAIL" in w]
    assert len(hits) == 1
    assert "RESEND_API_KEY" in hits[0]


def test_module_has_no_settings_side_effects():
    # Building the stub must not need a Resend key (deploys without it keep working).
    assert transports.PlatformTransactionalEmailTransport().send(
        _message(), idempotency_key="k"
    ) == DeliveryResult(status="not_configured")
