"""CC/BCC on campaign emails (ADR-0027): the one place that validates a CC/BCC
configuration, resolves it against a lead's frozen variables and filters the
result. Save, preview, render and send all use these functions."""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from app.core.errors import AppError
from app.modules.leads.normalization import normalize_email
from app.modules.templates.rendering import resolve_variable_value
from app.modules.templates.variables import is_valid_variable_name

logger = logging.getLogger(__name__)

MAX_PER_FIELD = 5
CC_MODES = ("INHERIT", "REPLACE", "NONE")
# Exactly one placeholder, nothing around it and no fallback: an address must
# never be assembled from lead data (D2).
_SINGLE_VARIABLE_RE = re.compile(r"^\{\{\s*([a-zA-Z0-9_.]+)\s*\}\}$")


@dataclass(frozen=True)
class DroppedRecipient:
    field: str  # "cc" | "bcc"
    entry: str
    reason: str


@dataclass(frozen=True)
class FilteredRecipients:
    cc: tuple[str, ...]
    bcc: tuple[str, ...]
    dropped: tuple[DroppedRecipient, ...]

    @property
    def recipient_count(self) -> int:
        """To + CC + BCC: what Gmail and Exchange count against a mailbox (D7)."""
        return 1 + len(self.cc) + len(self.bcc)


def _invalid(message: str) -> AppError:
    return AppError("validation_error", message, status_code=422)


def _canonical(address: str) -> str | None:
    try:
        return normalize_email(address).canonical
    except AppError:
        return None


def _entry_key(entry: str) -> str:
    """Identity for duplicate checks: the canonical address, or the variable."""
    match = _SINGLE_VARIABLE_RE.match(entry)
    return f"var:{match.group(1)}" if match else (_canonical(entry) or entry)


def _validate_list(
    entries: Sequence[str] | None, label: str, *, allow_variables: bool
) -> list[str]:
    cleaned: list[str] = []
    for raw in entries or ():
        entry = (raw or "").strip()
        if not entry:
            continue
        if "{" in entry or "}" in entry:
            match = _SINGLE_VARIABLE_RE.match(entry)
            if not allow_variables:
                raise _invalid(f"{label} must be email addresses, not variables")
            if match is None:
                raise _invalid(
                    f"Each {label} entry must be one address or exactly one variable, "
                    "such as {{custom.assistant_email}}"
                )
            if not is_valid_variable_name(match.group(1)):
                raise _invalid(f"Unknown variable '{match.group(1)}' in {label}")
        else:
            try:
                entry = normalize_email(entry).original
            except AppError as exc:
                raise _invalid(
                    f"{label}: '{entry[:80]}' is not a valid email address"
                ) from exc
        cleaned.append(entry)
    if len(cleaned) > MAX_PER_FIELD:
        raise _invalid(f"At most {MAX_PER_FIELD} {label} addresses per email")
    keys = [_entry_key(e) for e in cleaned]
    if len(set(keys)) != len(keys):
        raise _invalid(f"An address appears more than once in {label}")
    return cleaned


def validate_cc_bcc(
    cc: Sequence[str] | None,
    bcc: Sequence[str] | None,
    *,
    sender_addresses: Iterable[str] = (),
) -> tuple[list[str], list[str]]:
    """Validate a CC/BCC configuration on save (D2); returns the cleaned lists."""
    clean_cc = _validate_list(cc, "CC", allow_variables=True)
    clean_bcc = _validate_list(bcc, "BCC", allow_variables=True)
    if {_entry_key(e) for e in clean_cc} & {_entry_key(e) for e in clean_bcc}:
        raise _invalid("An address cannot be in both CC and BCC")
    senders = {c for c in (_canonical(s) for s in sender_addresses if s) if c}
    if any(_entry_key(e) in senders for e in (*clean_cc, *clean_bcc)):
        raise _invalid("The sending mailbox cannot be copied on its own emails")
    return clean_cc, clean_bcc


def validate_typed_addresses(
    cc: Sequence[str] | None, bcc: Sequence[str] | None
) -> tuple[list[str], list[str]]:
    """The test-send dialog's own addresses (D12): literal addresses only."""
    clean_cc = _validate_list(cc, "CC", allow_variables=False)
    clean_bcc = _validate_list(bcc, "BCC", allow_variables=False)
    if {_entry_key(e) for e in clean_cc} & {_entry_key(e) for e in clean_bcc}:
        raise _invalid("An address cannot be in both CC and BCC")
    return clean_cc, clean_bcc


def effective_cc_bcc(
    campaign_cc: Sequence[str],
    campaign_bcc: Sequence[str],
    step_mode: str,
    step_cc: Sequence[str],
    step_bcc: Sequence[str],
    *,
    parent_cc: Sequence[str] | None = None,
) -> tuple[list[str], list[str]]:
    """The configuration one step sends with (D1). A same-thread step that
    inherits keeps what its thread already showed as CC (`parent_cc`, D6)."""
    if step_mode == "NONE":
        return [], []
    if step_mode == "REPLACE":
        return list(step_cc), list(step_bcc)
    cc = list(parent_cc) if parent_cc is not None else list(campaign_cc)
    return cc, list(campaign_bcc)


def resolve_entries(
    entries: Sequence[str], variables: Mapping[str, Any], field: str = ""
) -> tuple[list[str], list[DroppedRecipient]]:
    """Resolve variables against the lead's own frozen data (D3). An empty or
    invalid value is dropped, never an error."""
    addresses: list[str] = []
    dropped: list[DroppedRecipient] = []
    for entry in entries:
        match = _SINGLE_VARIABLE_RE.match(entry)
        value = (
            resolve_variable_value(match.group(1), None, variables) if match else entry
        )
        if not value.strip():
            dropped.append(DroppedRecipient(field, entry, "empty"))
            continue
        try:
            addresses.append(normalize_email(value).original)
        except AppError:
            dropped.append(DroppedRecipient(field, entry, "invalid"))
    return addresses, dropped


def canonical_addresses(*lists: Iterable[str]) -> set[str]:
    """Canonical forms of every valid address, for the blocked-address lookup."""
    return {c for values in lists for c in (_canonical(a) for a in values) if c}


def filter_recipients(
    cc: Sequence[str],
    bcc: Sequence[str],
    *,
    to_address: str,
    sender_address: str | None,
    blocked: Mapping[str, str],
    refuse_bcc: bool = False,
) -> FilteredRecipients:
    """Drop what must never be copied (D4). `blocked` maps canonical addresses
    to a reason (`suppressed`, `other_lead`) found by the caller."""
    seen = {c for c in (_canonical(to_address),) if c}
    sender = _canonical(sender_address) if sender_address else None
    kept: dict[str, list[str]] = {"cc": [], "bcc": []}
    dropped: list[DroppedRecipient] = []
    for field, values in (("cc", cc), ("bcc", bcc)):
        for address in values:
            canonical = _canonical(address)
            if canonical is None:
                reason = "invalid"
            elif canonical == _canonical(to_address):
                reason = "is_recipient"
            elif sender is not None and canonical == sender:
                reason = "is_sender"
            elif canonical in seen:
                reason = "duplicate"
            elif canonical in blocked:
                reason = blocked[canonical]
            elif field == "bcc" and refuse_bcc:
                reason = "provider_bcc_refused"
            else:
                seen.add(canonical)
                kept[field].append(address)
                continue
            dropped.append(DroppedRecipient(field, address, reason))
    return FilteredRecipients(tuple(kept["cc"]), tuple(kept["bcc"]), tuple(dropped))


def log_dropped(
    message_id: Any, stage: str, dropped: Sequence[DroppedRecipient]
) -> None:
    """Addresses are never logged, only where and why (D15)."""
    for item in dropped:
        logger.info(
            "cc_recipient_dropped",
            extra={
                "message_id": str(message_id),
                "stage": stage,
                "field": item.field,
                "reason": item.reason,
            },
        )
