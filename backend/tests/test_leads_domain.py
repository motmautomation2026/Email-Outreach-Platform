from __future__ import annotations

import uuid

import pytest

from app.core.errors import AppError
from app.modules.leads.normalization import (
    clean_optional_text,
    normalize_email,
    validate_custom_fields,
)
from app.modules.leads.pagination import (
    decode_cursor,
    decode_sorted_cursor,
    encode_cursor,
    encode_sorted_cursor,
    normalize_limit,
)


def test_email_normalization_preserves_plus_and_dots() -> None:
    result = normalize_email(" Alice.Example+demo@EXAMPLE.COM ")

    assert result.original == "Alice.Example+demo@EXAMPLE.COM"
    assert result.canonical == "alice.example+demo@example.com"
    assert result.normalization_version == 1


def test_email_normalization_rejects_display_name_and_controls() -> None:
    with pytest.raises(AppError, match="single mailbox"):
        normalize_email("Alice <alice@example.com>")

    with pytest.raises(AppError):
        normalize_email("alice\n@example.com")


def test_email_normalization_rejects_malformed_domain() -> None:
    with pytest.raises(AppError, match="domain"):
        normalize_email("alice@example")

    with pytest.raises(AppError, match="domain"):
        normalize_email("alice@-example.com")


def test_optional_text_is_trimmed_and_empty_becomes_none() -> None:
    assert clean_optional_text("  Acme  ", "Company") == "Acme"
    assert clean_optional_text("   ", "Company") is None


def test_custom_fields_must_be_bounded_json_object() -> None:
    assert validate_custom_fields({"segment": "founder"}) == {"segment": "founder"}

    with pytest.raises(AppError, match="16KB"):
        validate_custom_fields({"large": "x" * 20_000})


def test_cursor_roundtrip_and_bounds() -> None:
    lead_id = uuid.uuid4()
    assert decode_cursor(encode_cursor(lead_id)) == lead_id
    assert normalize_limit(25) == 25
    assert normalize_limit(10_000) == 100

    with pytest.raises(AppError, match="Cursor"):
        decode_cursor("not-a-cursor")


def test_sorted_cursor_only_continues_its_own_ordering() -> None:
    from datetime import UTC, datetime

    lead_id = uuid.uuid4()
    stamp = datetime(2026, 1, 1, tzinfo=UTC)
    created = encode_sorted_cursor("created_desc", stamp, lead_id)
    assert decode_sorted_cursor(created, "created_desc") == (stamp.isoformat(), lead_id)
    # Inside the NULL tail the key is None.
    tail = encode_sorted_cursor("name_asc", None, lead_id)
    assert decode_sorted_cursor(tail, "name_asc") == (None, lead_id)
    # The legacy id cursor still works without a sort.
    assert decode_sorted_cursor(encode_cursor(lead_id), None) == (None, lead_id)
    for cursor, sort in (
        (created, "created_asc"),
        (created, None),
        (encode_cursor(lead_id), "name_asc"),
        ("garbage", "name_asc"),
    ):
        with pytest.raises(AppError) as info:
            decode_sorted_cursor(cursor, sort)
        assert info.value.status_code == 422


def test_unknown_sort_is_rejected_before_querying() -> None:
    from app.api.deps import WorkspaceContext
    from app.modules.leads.service import LeadService

    service = LeadService.__new__(LeadService)
    service.repo = None  # type: ignore[assignment]  # must not be reached
    context = WorkspaceContext(
        workspace_id=uuid.uuid4(), user_id=uuid.uuid4(), role_code="MEMBER"
    )
    with pytest.raises(AppError) as info:
        service.list_leads(
            context,
            limit=25,
            cursor=None,
            query=None,
            status="ACTIVE",
            list_id=None,
            sort="newest",
        )
    assert info.value.status_code == 422


# --- I-71: an erased lead refuses every write --------------------------------


class _ErasedLeadRepo:
    """Only what the guard reads; any write reaching the repo fails the test."""

    def __init__(self, erased_at: object) -> None:
        self.row = {"id": uuid.uuid4(), "erased_at": erased_at}

    def get_lead(self, *, workspace_id: object, lead_id: object) -> dict[str, object]:
        return self.row

    def update_lead(self, **_: object) -> None:
        raise AssertionError("an erased lead must never reach UPDATE")

    def ensure_recipient_address(self, **_: object) -> None:
        raise AssertionError("an erased lead must never create a recipient address")


@pytest.mark.parametrize("action", ["update", "archive", "unarchive"])
def test_erased_lead_writes_are_refused_with_lead_erased(action: str) -> None:
    from app.api.deps import WorkspaceContext
    from app.modules.leads.service import LeadService
    from app.schemas.leads import ExpectedVersionIn, LeadUpdateIn

    service = LeadService.__new__(LeadService)
    service.repo = _ErasedLeadRepo(erased_at="2026-12-01T00:00:00Z")  # type: ignore[assignment]
    ctx = WorkspaceContext(
        workspace_id=uuid.uuid4(), user_id=uuid.uuid4(), role_code="OWNER"
    )
    lead_id = uuid.uuid4()

    with pytest.raises(AppError) as caught:
        if action == "update":
            service.update_lead(
                ctx, lead_id, LeadUpdateIn(email="new@example.com", expected_version=1)
            )
        elif action == "archive":
            service.archive_lead(ctx, lead_id, ExpectedVersionIn(expected_version=1))
        else:
            service.unarchive_lead(ctx, lead_id, ExpectedVersionIn(expected_version=1))

    assert caught.value.code == "lead_erased"
    assert caught.value.status_code == 409


def test_row_without_erased_at_column_is_not_treated_as_erased() -> None:
    """Before migration 0033 the row has no erased_at key; the guard must pass."""
    from app.modules.leads.service import LeadService

    service = LeadService.__new__(LeadService)
    repo = _ErasedLeadRepo(erased_at=None)
    del repo.row["erased_at"]
    service.repo = repo  # type: ignore[assignment]
    service._assert_not_erased(uuid.uuid4(), uuid.uuid4())
