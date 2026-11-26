"""Platform transactional email (ADR-0008, ADR-0022).

CRITICAL ARCHITECTURAL BOUNDARY: platform email (invitations, later password
reset and alerts) must NEVER be routed through customer outreach mailboxes or
customer OAuth/SMTP accounts, and this provider is never used for outreach.

Nothing here logs the API key, the recipient, the subject, the body or a
provider response body (which may echo the request): only the category, the
outcome and the HTTP status.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, Protocol

import httpx

from app.core.config import get_settings

logger = logging.getLogger(__name__)

DeliveryStatus = Literal["sent", "failed", "not_configured"]


@dataclass(frozen=True)
class TransactionalEmailMessage:
    to_email: str
    subject: str
    body_text: str
    body_html: str | None = None
    category: str = "platform_notification"


@dataclass(frozen=True)
class DeliveryResult:
    status: DeliveryStatus
    # timeout | network | auth | rate_limited | rejected | server_error
    error_category: str | None = None
    http_status: int | None = None


class TransactionalEmailProvider(Protocol):
    def send(
        self, message: TransactionalEmailMessage, *, idempotency_key: str
    ) -> DeliveryResult: ...


class PlatformTransactionalEmailTransport:
    """The "none" provider: delivers nothing and reports not_configured."""

    # Recorded only when APP_ENV=test: in production this list would grow forever
    # and hold raw invite URLs.
    _sent_messages: list[tuple[TransactionalEmailMessage, datetime]] = []

    def send(
        self, message: TransactionalEmailMessage, *, idempotency_key: str
    ) -> DeliveryResult:
        logger.info(
            "Platform transactional email not sent (no provider configured)",
            extra={"category": message.category},
        )
        if get_settings().app_env == "test":
            self._sent_messages.append((message, datetime.now(UTC)))
        return DeliveryResult(status="not_configured")

    @classmethod
    def get_sent_messages(cls) -> list[TransactionalEmailMessage]:
        return [msg for msg, _ in cls._sent_messages]

    @classmethod
    def clear_sent_messages(cls) -> None:
        cls._sent_messages.clear()


class ResendEmailProvider:
    """Resend's send-email API over httpx: one attempt, short timeouts (D2)."""

    URL = "https://api.resend.com/emails"

    def __init__(
        self,
        *,
        api_key: str,
        from_address: str,
        reply_to: str | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._api_key = api_key
        self.from_address = from_address
        self.reply_to = reply_to or None
        self._transport = transport
        # shortcut: httpx bounds each phase (connect 3 s; read/write/pool 10 s),
        # not the whole call; a total deadline needs a watchdog if this ever matters.
        self.timeout = httpx.Timeout(10.0, connect=3.0)

    def __repr__(self) -> str:  # never show the key
        return f"ResendEmailProvider(from_address={self.from_address!r})"

    def send(
        self, message: TransactionalEmailMessage, *, idempotency_key: str
    ) -> DeliveryResult:
        payload: dict[str, Any] = {
            "from": self.from_address,
            "to": [message.to_email],
            "subject": message.subject,
            "text": message.body_text,
        }
        if message.body_html is not None:
            payload["html"] = message.body_html
        if self.reply_to:
            payload["reply_to"] = self.reply_to
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Idempotency-Key": idempotency_key,
        }
        try:
            with httpx.Client(
                transport=self._transport, timeout=self.timeout
            ) as client:
                response = client.post(self.URL, json=payload, headers=headers)
        except httpx.TimeoutException:
            return self._failed(message, "timeout", None)
        except httpx.HTTPError:
            return self._failed(message, "network", None)

        status = response.status_code
        if 200 <= status < 300:
            logger.info(
                "Platform transactional email accepted by Resend",
                extra={"category": message.category, "http_status": status},
            )
            return DeliveryResult(status="sent", http_status=status)
        if status in (401, 403):
            category = "auth"
        elif status == 429:
            category = "rate_limited"
        elif status >= 500:
            category = "server_error"
        else:
            category = "rejected"
        return self._failed(message, category, status)

    @staticmethod
    def _failed(
        message: TransactionalEmailMessage, category: str, status: int | None
    ) -> DeliveryResult:
        logger.warning(
            "Platform transactional email failed",
            extra={
                "category": message.category,
                "error_category": category,
                "http_status": status,
            },
        )
        return DeliveryResult(
            status="failed", error_category=category, http_status=status
        )


def transactional_email_config_warning(settings: Any) -> str | None:
    """The one startup warning for an incomplete or unknown setup, or None."""
    provider = (settings.transactional_email_provider or "none").strip().lower()
    if provider == "none":
        return None
    if provider != "resend":
        return (
            f"TRANSACTIONAL_EMAIL_PROVIDER={provider!r} is not supported (use 'resend' "
            "or 'none'); invitation emails are not sent and the link is shown instead."
        )
    has_key = bool(settings.resend_api_key.get_secret_value())
    has_from = bool(settings.transactional_email_from.strip())
    missing = [
        name
        for name, present in (
            ("RESEND_API_KEY", has_key),
            ("TRANSACTIONAL_EMAIL_FROM", has_from),
        )
        if not present
    ]
    if missing:
        return (
            "TRANSACTIONAL_EMAIL_PROVIDER=resend but "
            + " and ".join(missing)
            + " not set; invitation emails are not sent and the link is shown instead."
        )
    return None


def build_transactional_email_provider(settings: Any) -> TransactionalEmailProvider:
    provider = (settings.transactional_email_provider or "").strip().lower()
    if provider == "resend" and transactional_email_config_warning(settings) is None:
        return ResendEmailProvider(
            api_key=settings.resend_api_key.get_secret_value(),
            from_address=settings.transactional_email_from.strip(),
            reply_to=settings.transactional_email_reply_to.strip() or None,
        )
    return PlatformTransactionalEmailTransport()
