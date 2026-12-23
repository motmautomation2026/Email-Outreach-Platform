"""CC/BCC per provider (ADR-0027 D5, D14): what each adapter puts on the wire.
Fakes only (httpx.MockTransport, a fake SMTP connection). No email is sent."""

# ruff: noqa: E501
from __future__ import annotations

import base64
import json
import re
from email import message_from_bytes
from email.policy import default as default_policy

import httpx
import pytest

from app.core.errors import AppError
from app.modules.mailboxes.providers import smtp as smtp_module
from app.modules.mailboxes.providers.base import OutboundMessageEnvelope
from app.modules.mailboxes.providers.gmail import GmailProvider
from app.modules.mailboxes.providers.message_builder import build_rfc5322_message
from app.modules.mailboxes.providers.microsoft import MicrosoftGraphProvider
from app.modules.mailboxes.providers.smtp import SmtpProvider
from tests.test_graph_same_thread import FakeGraph

BASE = dict(
    to_address="lead@example.com",
    from_address="sales@company.com",
    from_name="Sales Team",
    subject="Introduction",
    body_html="<p>Hello</p>",
    body_text="Hello",
    rfc_message_id="<fixed@company.com>",
)
PLAIN = OutboundMessageEnvelope(**BASE)
COPIED = OutboundMessageEnvelope(**BASE, cc_addresses=("boss@company.com", "pa@example.com"), bcc_addresses=("crm@company.com",))


def _headers(raw: bytes):
    return message_from_bytes(raw, policy=default_policy)


# --- MIME builder -----------------------------------------------------------------


# Recorded from the builder BEFORE CC/BCC existed (commit 1b501c7); MIME
# boundaries are random, so they are normalised before comparing.
GOLDEN_MIME = b'From: Sales Team <sales@company.com>\nTo: lead@example.com\nSubject: Introduction\nMessage-ID: <fixed@company.com>\nMIME-Version: 1.0\nContent-Type: multipart/alternative;\n boundary="BOUNDARY"\n\n--BOUNDARY\nContent-Type: text/plain; charset="utf-8"\nContent-Transfer-Encoding: 7bit\n\nHello\n\n--BOUNDARY\nContent-Type: text/html; charset="utf-8"\nContent-Transfer-Encoding: 7bit\nMIME-Version: 1.0\n\n<p>Hello</p>\n\n--BOUNDARY--\n'
GOLDEN_GRAPH_DRAFT = {"subject": "Introduction", "body": {"contentType": "HTML", "content": "<p>Hello</p>"}, "toRecipients": [{"emailAddress": {"address": "lead@example.com"}}], "from": {"emailAddress": {"address": "sales@company.com", "name": "Sales Team"}}}
GOLDEN_GRAPH_REPLY_PATCH = {"subject": "Re: Introduction", "body": {"contentType": "HTML", "content": "<p>Hello</p>"}, "toRecipients": [{"emailAddress": {"address": "lead@example.com"}}], "ccRecipients": [], "bccRecipients": [], "from": {"emailAddress": {"address": "sales@company.com", "name": "Sales Team"}}}


def _stable(raw: bytes) -> bytes:
    return re.sub(rb"=+\d+==", b"BOUNDARY", raw)


def test_no_cc_bcc_builds_byte_identical_mime() -> None:
    """Regression (D14): without CC/BCC the MIME is exactly what it was."""
    assert _stable(build_rfc5322_message(PLAIN).as_bytes()) == GOLDEN_MIME
    assert _stable(build_rfc5322_message(PLAIN, include_bcc=True).as_bytes()) == GOLDEN_MIME


def test_builder_writes_cc_and_writes_bcc_only_when_asked() -> None:
    msg = build_rfc5322_message(COPIED)
    assert msg["Cc"] == "boss@company.com, pa@example.com"
    assert msg["Bcc"] is None
    with_bcc = build_rfc5322_message(COPIED, include_bcc=True)
    assert with_bcc["Bcc"] == "crm@company.com"


# --- Gmail ------------------------------------------------------------------------


def _gmail(captured: list[dict]):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"payload": {"headers": []}})
        captured.append(json.loads(request.content))
        return httpx.Response(200, json={"id": "m1", "threadId": "t1"})

    return GmailProvider(client_id="i", client_secret="s", http_client=httpx.Client(transport=httpx.MockTransport(handler)))


def _gmail_raw(envelope: OutboundMessageEnvelope) -> bytes:
    captured: list[dict] = []
    assert _gmail(captured).send_message({"access_token": "t"}, envelope).status == "ACCEPTED"
    return base64.urlsafe_b64decode(captured[0]["raw"])


def test_gmail_sends_cc_and_bcc_in_the_raw_message() -> None:
    """The Gmail API has no envelope: BCC recipients are addressed by the Bcc
    header, which Gmail delivers to and removes (D5, verified by the owner)."""
    msg = _headers(_gmail_raw(COPIED))
    assert msg["Cc"] == "boss@company.com, pa@example.com"
    assert msg["Bcc"] == "crm@company.com"
    assert msg["To"] == "lead@example.com"


def test_gmail_without_cc_sends_byte_identical_mime() -> None:
    assert _stable(_gmail_raw(PLAIN)) == GOLDEN_MIME


# --- SMTP -------------------------------------------------------------------------


class _Conn:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def send_message(self, msg, from_addr=None, to_addrs=None):
        self.calls.append((msg.as_bytes(), from_addr, list(to_addrs)))
        return {}

    def quit(self):
        return None


def _smtp_send(monkeypatch: pytest.MonkeyPatch, envelope: OutboundMessageEnvelope) -> tuple[bytes, str, list[str]]:
    conn = _Conn()
    monkeypatch.setattr(SmtpProvider, "_connect_and_auth", lambda self, credential: conn)
    monkeypatch.setattr(smtp_module, "_safe_quit", lambda c: None)
    assert SmtpProvider().send_message({}, envelope).status == "ACCEPTED"
    return conn.calls[0]


def test_smtp_envelope_has_cc_and_bcc_but_the_message_has_no_bcc(monkeypatch: pytest.MonkeyPatch) -> None:
    raw, sender, rcpt = _smtp_send(monkeypatch, COPIED)
    assert rcpt == ["lead@example.com", "boss@company.com", "pa@example.com", "crm@company.com"]
    assert sender == "sales@company.com"
    msg = _headers(raw)
    assert msg["Cc"] == "boss@company.com, pa@example.com"
    assert msg["Bcc"] is None and b"crm@company.com" not in raw


def test_smtp_without_cc_sends_to_the_lead_only(monkeypatch: pytest.MonkeyPatch) -> None:
    raw, _, rcpt = _smtp_send(monkeypatch, PLAIN)
    assert rcpt == ["lead@example.com"] and _stable(raw) == GOLDEN_MIME


@pytest.mark.parametrize(
    ("refused", "status"),
    [
        # The lead refused while a copy is accepted: smtplib does not raise.
        ({"lead@example.com": (550, b"no such user")}, "DEFINITIVELY_REJECTED"),
        # Only a copy refused: the lead got the email.
        ({"pa@example.com": (550, b"no such user")}, "ACCEPTED"),
    ],
)
def test_smtp_lead_refused_while_a_copy_is_accepted_is_a_rejection(
    monkeypatch: pytest.MonkeyPatch, refused: dict, status: str
) -> None:
    conn = _Conn()
    monkeypatch.setattr(conn, "send_message", lambda *a, **k: refused)
    monkeypatch.setattr(SmtpProvider, "_connect_and_auth", lambda self, credential: conn)
    monkeypatch.setattr(smtp_module, "_safe_quit", lambda c: None)
    result = SmtpProvider().send_message({}, COPIED)
    assert result.status == status
    if status != "ACCEPTED":
        assert result.error_code == "recipient_refused"


# --- Microsoft Graph -----------------------------------------------------------------


def _graph_send(envelope: OutboundMessageEnvelope) -> FakeGraph:
    fake = FakeGraph()
    provider = MicrosoftGraphProvider(client_id="i", client_secret="s", http_client=httpx.Client(transport=httpx.MockTransport(fake)))
    assert provider.send_message({"access_token": "t"}, envelope).status == "ACCEPTED"
    return fake


def _draft_body(fake: FakeGraph) -> dict:
    return next(body for method, path, body in fake.calls if method == "POST" and path == "/v1.0/me/messages")


def test_graph_uses_cc_and_bcc_recipient_lists() -> None:
    draft = _draft_body(_graph_send(COPIED))
    assert draft["ccRecipients"] == [{"emailAddress": {"address": "boss@company.com"}}, {"emailAddress": {"address": "pa@example.com"}}]
    assert draft["bccRecipients"] == [{"emailAddress": {"address": "crm@company.com"}}]


def test_graph_payload_without_cc_is_unchanged() -> None:
    assert _draft_body(_graph_send(PLAIN)) == GOLDEN_GRAPH_DRAFT
    fake = _graph_send(OutboundMessageEnvelope(**{**BASE, "subject": "Re: Introduction"}, in_reply_to="<parent-1@outlook.com>"))
    assert next(body for method, _, body in fake.calls if method == "PATCH") == GOLDEN_GRAPH_REPLY_PATCH


def test_graph_reply_draft_keeps_cc_and_bcc() -> None:
    fake = _graph_send(OutboundMessageEnvelope(**{**BASE, "subject": "Re: Introduction"}, cc_addresses=("boss@company.com",), bcc_addresses=("crm@company.com",), in_reply_to="<parent-1@outlook.com>"))
    patch = next(body for method, _, body in fake.calls if method == "PATCH")
    assert patch["ccRecipients"] == [{"emailAddress": {"address": "boss@company.com"}}]
    assert patch["bccRecipients"] == [{"emailAddress": {"address": "crm@company.com"}}]


# --- header injection (every provider) -------------------------------------------------


@pytest.mark.parametrize("field", ["cc_addresses", "bcc_addresses"])
def test_every_provider_refuses_newlines_in_cc_or_bcc(monkeypatch: pytest.MonkeyPatch, field: str) -> None:
    bad = OutboundMessageEnvelope(**BASE, **{field: ("ok@x.test\r\nBcc: evil@x.test",)})
    monkeypatch.setattr(SmtpProvider, "_connect_and_auth", lambda self, credential: _Conn())
    for provider in (
        _gmail([]),
        SmtpProvider(),
        MicrosoftGraphProvider(client_id="i", client_secret="s", http_client=httpx.Client(transport=httpx.MockTransport(FakeGraph()))),
    ):
        with pytest.raises(AppError) as exc:
            provider.send_message({"access_token": "t"}, bad)
        assert exc.value.code == "header_injection"
