"""Delivery-status notification (bounce) detection and parsing.

A bounce arrives as an ordinary inbound message from the recipient's mail
system. It is not a reply: it must never stop a sequence as a "replied" lead or
count as Replied. It IS the authoritative evidence that a message was not
delivered, and it names the original message, which is how it is attached to the
right campaign email even days after the send.

Only facts present in the notification are extracted; nothing is guessed. The
hard/soft split follows the RFC 3463 status class the remote server reported
(5.x.x permanent, 4.x.x transient) and falls back to the DSN ``Action`` field.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_MAX_DIAGNOSTIC_CHARS = 300

_DSN_SENDER_PREFIXES = ("mailer-daemon@", "postmaster@")
_DSN_SUBJECT_MARKERS = (
    "undeliverable",
    "delivery status notification",
    "delivery failure",
    "mail delivery failed",
    "mail delivery system",
    "returned mail",
    "failure notice",
    "undelivered mail",
    "message not delivered",
    "delivery has failed",
)

# Notices with no parseable report. A person answering one starts with "Re:".
_NOTICE_SENDER_RE = re.compile(
    r"^(?:systemmailbox\{|"
    r"(?:mailer[-_.]?daemon|mail[-_.]?daemon|mdaemon|postmaster|no[-_.]?reply)(?![a-z0-9]))",
    re.I,
)
_EXPIRED_SUBJECT_RE = re.compile(r"^\s*expired:", re.I)
_USER_UNKNOWN_SUBJECT_RE = re.compile(r"^\s*warning:.*\buser unknown\b", re.I)

# "The address does not exist", in the words mail servers use (I-110).
_UNKNOWN_USER_RE = re.compile(
    r"\b(?:user unknown|unknown user|no such user|user does not exist"
    r"|(?:mailbox|user|recipient) (?:was )?not found|mailbox does not exist)\b",
    re.I,
)
# MDaemon: "Warning: jane@target.test - User unknown!", or only the local part.
_WARNING_NAME_RE = re.compile(r"^\s*warning:\s*<?([^\s<>]+)>?\s*-", re.I)
_DAEMON_SENDER_RE = re.compile(
    r"^(?:mailer[-_.]?daemon|mail[-_.]?daemon|mdaemon|postmaster)(?![a-z0-9])", re.I
)

_FINAL_RECIPIENT_RE = re.compile(
    r"(?im)^\s*(?:Final|Original)-Recipient:\s*(?:rfc822\s*;)?\s*<?([^\s<>;,]+@[^\s<>;,]+)>?"
)
_ACTION_RE = re.compile(r"(?im)^\s*Action:\s*([a-z-]+)")
_STATUS_HEADER_RE = re.compile(r"(?im)^\s*Status:\s*([245])\.(\d{1,3})\.(\d{1,3})")
_STATUS_ANYWHERE_RE = re.compile(r"(?<![\d.])([245])\.(\d{1,3})\.(\d{1,3})(?![\d.])")
_DIAGNOSTIC_RE = re.compile(r"(?im)^\s*Diagnostic-Code:\s*(?:smtp\s*;)?\s*(.+)$")
_ORIGINAL_MESSAGE_ID_RE = re.compile(r"(?im)^\s*Message-I[Dd]:\s*(<[^>\s]+>)")
_ORIGINAL_REFERENCE_RE = re.compile(r"(?im)^\s*(?:In-Reply-To|References):\s*(.+)$")
_ANGLE_ID_RE = re.compile(r"<[^>\s]+>")
_EMAIL_RE = re.compile(r"[\w.+'-]+@[\w-]+(?:\.[\w-]+)+")


@dataclass(frozen=True)
class DeliveryReport:
    """What a bounce notification says about the message it refers to."""

    bounce_type: str  # HARD | SOFT | UNKNOWN
    failed_recipient: str | None
    status_code: str | None
    diagnostic: str | None
    # Message-ID of the bounced email itself (from its returned headers).
    original_message_ids: list[str] = field(default_factory=list)
    # In-Reply-To/References of the returned headers: weaker, earlier messages.
    referenced_message_ids: list[str] = field(default_factory=list)
    # A "user unknown" notice that is no real report (I-110): it is evidence about
    # the address it names and nothing else, even when it quotes our email.
    named_address_only: bool = False


def looks_like_delivery_report(
    *, from_address: str, subject: str, headers: dict[str, str]
) -> bool:
    """Cheap header-level test for "this may be a bounce"."""
    sender = (from_address or "").strip().lower()
    content_type = headers.get("content-type", "").lower()
    if "multipart/report" in content_type or "delivery-status" in content_type:
        return True
    if "x-ms-exchange-message-is-ndr" in {k.lower() for k in headers}:
        return True
    if sender.startswith(_DSN_SENDER_PREFIXES):
        return True
    subject_looks_like_ndr = any(
        marker in (subject or "").lower() for marker in _DSN_SUBJECT_MARKERS
    )
    return subject_looks_like_ndr and (
        headers.get("auto-submitted", "").lower() not in ("", "no")
        or sender.startswith(("microsoftexchange", "no-reply@", "noreply@"))
    )


def is_delivery_notice(
    *, from_address: str, subject: str, in_reply_to: str | None
) -> bool:
    """A mail system's notice rather than a person's reply (I-109): sent by a
    system address (mailer-daemon, no-reply, Exchange "SystemMailbox{guid}"), or
    "Expired: <our subject>", both even when they quote our Message-ID, or
    "Warning: x@y - User unknown!" that answers no email. One that names the
    dead address is a hard bounce (see parse_delivery_report); any other is only
    kept from counting as a reply."""
    if _NOTICE_SENDER_RE.match((from_address or "").strip()):
        return True
    if _EXPIRED_SUBJECT_RE.match(subject or ""):
        return True
    return not in_reply_to and bool(_USER_UNKNOWN_SUBJECT_RE.match(subject or ""))


def _classify(status_class: str | None, subcode: str | None, action: str | None) -> str:
    if status_class == "5":
        # 5.2.2 (mailbox full) is reported as permanent but is recoverable.
        return "SOFT" if subcode == "2" else "HARD"
    if status_class == "4":
        return "SOFT"
    if status_class == "2":
        return "UNKNOWN"
    if action == "failed":
        return "HARD"
    if action in ("delayed", "delivered", "relayed", "expanded"):
        return "SOFT" if action == "delayed" else "UNKNOWN"
    return "UNKNOWN"


def _unknown_user_notice(
    *, from_address: str, subject: str, body: str, in_reply_to: str | None
) -> tuple[bool, str | None]:
    """Does this say an address does not exist, and which one? (I-110)

    A mail daemon may say it in the subject or the body. Any other sender only in
    a "Warning: ..." subject that answers no email, about an address at the
    sender's own domain: that is the recipient's server speaking."""
    sender = (from_address or "").strip().lower()
    sender_domain = sender.rpartition("@")[2]
    daemon = bool(_DAEMON_SENDER_RE.match(sender))
    if not daemon and (in_reply_to or not _USER_UNKNOWN_SUBJECT_RE.match(subject)):
        return False, None
    said = False
    for line in (subject, *(body.splitlines() if daemon else ())):
        if not _UNKNOWN_USER_RE.search(line):
            continue
        said = True
        found = _EMAIL_RE.search(line)
        address = found.group(0).lower() if found else None
        if address is None and (name := _WARNING_NAME_RE.match(line)):
            if "@" not in name.group(1) and sender_domain:
                address = f"{name.group(1).lower()}@{sender_domain}"
        if address is None:
            continue
        domain = address.rpartition("@")[2]
        if daemon or f".{sender_domain}".endswith(f".{domain}") or (
            f".{domain}".endswith(f".{sender_domain}")
        ):
            return True, address
    return said and daemon, None


def parse_delivery_report(
    *,
    from_address: str,
    subject: str,
    headers: dict[str, str],
    content_text: str | None,
    report_text: str | None,
    in_reply_to: str | None = None,
) -> DeliveryReport | None:
    """Return the parsed report, or None if the message is not a failure/delay
    notification (a successful-delivery DSN is not a bounce)."""
    says_unknown, unknown_address = _unknown_user_notice(
        from_address=from_address,
        subject=subject or "",
        body=content_text or "",
        in_reply_to=in_reply_to,
    )
    if not looks_like_delivery_report(
        from_address=from_address, subject=subject, headers=headers
    ):
        if unknown_address is None:
            return None
        return DeliveryReport(
            bounce_type="HARD",
            failed_recipient=unknown_address,
            status_code=None,
            diagnostic="User unknown",
            named_address_only=True,
        )

    # The machine-readable part is authoritative; the human text is a fallback
    # (Exchange/Outlook NDRs often carry everything only in the body).
    structured = report_text or ""
    body = content_text or ""
    haystacks = [structured, body] if structured else [body]

    action_match = _ACTION_RE.search(structured) or _ACTION_RE.search(body)
    action = action_match.group(1).lower() if action_match else None

    status_match = _STATUS_HEADER_RE.search(structured)
    if status_match is None:
        for text in haystacks:
            status_match = _STATUS_ANYWHERE_RE.search(text)
            if status_match:
                break
    status_class = status_match.group(1) if status_match else None
    subcode = status_match.group(2) if status_match else None
    status_code = (
        ".".join(status_match.groups()) if status_match else None
    )

    bounce_type = _classify(status_class, subcode, action)
    if bounce_type == "UNKNOWN" and status_class == "2":
        return None  # a "delivered" receipt, not a failure
    if action in ("delivered", "relayed", "expanded"):
        return None

    recipient = None
    for candidate in (
        _FINAL_RECIPIENT_RE.search(structured),
        _FINAL_RECIPIENT_RE.search(body),
    ):
        if candidate:
            recipient = candidate.group(1).lower()
            break
    if recipient is None and headers.get("x-failed-recipients"):
        found = _EMAIL_RE.search(headers["x-failed-recipients"])
        recipient = found.group(0).lower() if found else None
    if says_unknown and status_class is None and action is None:
        bounce_type = "HARD"
        recipient = recipient or unknown_address

    diagnostic_match = _DIAGNOSTIC_RE.search(structured)
    diagnostic = (
        " ".join(diagnostic_match.group(1).split())[:_MAX_DIAGNOSTIC_CHARS]
        if diagnostic_match
        else None
    )

    ids: list[str] = []
    referenced: list[str] = []
    for text in haystacks:
        for match in _ORIGINAL_MESSAGE_ID_RE.finditer(text):
            if match.group(1) not in ids:
                ids.append(match.group(1))
        for match in _ORIGINAL_REFERENCE_RE.finditer(text):
            for ref in _ANGLE_ID_RE.findall(match.group(1)):
                if ref not in referenced and ref not in ids:
                    referenced.append(ref)

    return DeliveryReport(
        bounce_type=bounce_type,
        failed_recipient=recipient,
        status_code=status_code,
        diagnostic=diagnostic,
        original_message_ids=ids,
        referenced_message_ids=referenced,
    )
