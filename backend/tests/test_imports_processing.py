from __future__ import annotations

import hashlib
import uuid
from collections.abc import Mapping
from types import SimpleNamespace
from typing import Any

import pytest

from app.api.deps import WorkspaceContext
from app.core.config import Settings
from app.core.errors import AppError
from app.modules.imports.csv_parsing import (
    decode_csv_bytes,
    iter_csv_rows,
    parse_csv_preview,
)
from app.modules.imports.mapping import validate_mapping
from app.modules.imports.service import ImportService
from app.modules.leads.fields import PROFILE_FIELD_NAMES
from app.schemas.imports import LEADS_MAPPABLE_FIELDS, ImportCreateIn, ImportMappingIn


class _FakeLeads:
    def ensure_recipient_address(self, **_: Any) -> None:
        return None


class _FakeImportRepo:
    """Records what _process_row would write; `existing` emulates a duplicate."""

    def __init__(self, *, existing: bool = False) -> None:
        self.leads = _FakeLeads()
        self.existing = existing
        self.upserted: dict[str, Any] | None = None
        self.results: list[dict[str, Any]] = []
        self.members: list[dict[str, Any]] = []

    def upsert_lead(self, **kwargs: Any) -> tuple[uuid.UUID, bool]:
        self.upserted = kwargs
        return uuid.uuid4(), not self.existing

    def insert_row_result(self, **kwargs: Any) -> None:
        self.results.append(kwargs)

    def add_member_if_missing(self, **kwargs: Any) -> None:
        self.members.append(kwargs)


def _process(
    row: Mapping[str, str],
    mapping: dict[str, str],
    *,
    existing: bool = False,
    seen_ids: set[uuid.UUID] | None = None,
) -> tuple[str, _FakeImportRepo]:
    service = ImportService.__new__(ImportService)
    repo = _FakeImportRepo(existing=existing)
    service.repo = repo  # type: ignore[assignment]
    outcome = service._process_row(
        workspace_id=uuid.uuid4(),
        import_id=uuid.uuid4(),
        import_kind="LEADS",
        mapping=mapping,
        list_id=None,
        initiator_id=uuid.uuid4(),
        row_number=1,
        row=dict(row),
        seen_ids=set() if seen_ids is None else seen_ids,
        existing_leads="skip",  # fill and overwrite: test_imports_real_db.py
    )
    return outcome, repo


# --- mapping ------------------------------------------------------------


def test_every_profile_field_is_mappable() -> None:
    assert set(PROFILE_FIELD_NAMES) <= LEADS_MAPPABLE_FIELDS
    assert {"email", "first_name", "last_name", "company", "title"} <= (
        LEADS_MAPPABLE_FIELDS
    )


def test_mapping_accepts_new_fields_and_existing_five_field_mappings() -> None:
    headers = ["Email", "Job", "Phone #"]
    new = validate_mapping(
        "LEADS",
        ImportMappingIn(columns={"email": "Email", "title": "Job", "phone": "Phone #"}),
        headers,
    )
    assert new == {"email": "Email", "title": "Job", "phone": "Phone #"}

    legacy = validate_mapping(
        "LEADS", ImportMappingIn(columns={"email": "Email", "title": "Job"}), headers
    )
    assert legacy == {"email": "Email", "title": "Job"}


@pytest.mark.parametrize(
    "target",
    ["workspace_id", "status", "custom_fields", "validation_status", "industry"],
)
def test_mapping_still_rejects_non_allow_listed_targets(target: str) -> None:
    with pytest.raises(AppError, match="Unsupported mapping target"):
        validate_mapping(
            "LEADS",
            ImportMappingIn(columns={"email": "Email", target: "Email"}),
            ["Email"],
        )


def test_suppression_imports_cannot_map_profile_fields() -> None:
    with pytest.raises(AppError, match="Unsupported mapping target"):
        validate_mapping(
            "SUPPRESSION",
            ImportMappingIn(columns={"email": "Email", "phone": "Phone"}),
            ["Email", "Phone"],
        )


# --- csv ----------------------------------------------------------------


def test_bom_csv_with_legacy_headers_still_parses() -> None:
    text = decode_csv_bytes(
        "﻿email,first_name,company\nada@example.com,Ada,Analytical\n".encode()
    )
    assert list(iter_csv_rows(text)) == [
        (1, {"email": "ada@example.com", "first_name": "Ada", "company": "Analytical"})
    ]


# --- row processing -----------------------------------------------------


def test_row_with_all_new_fields_is_stored_normalized() -> None:
    outcome, repo = _process(
        {
            "Email": "Ada@Example.com",
            "Phone": "+44 20 7946 0958",
            "Site": "example.com",
            "LI": "linkedin.com/in/ada",
            "Years": "7",
            "City": " Berlin ",
            "Founded": "1999",
            "CLI": "https://www.linkedin.com/company/acme",
        },
        {
            "email": "Email",
            "phone": "Phone",
            "website": "Site",
            "linkedin_url": "LI",
            "experience_years": "Years",
            "city": "City",
            "company_founded_year": "Founded",
            "company_linkedin_url": "CLI",
        },
    )

    assert outcome == "ACCEPTED"
    assert repo.upserted is not None
    assert repo.upserted["profile"] == {
        "phone": "+442079460958",
        "linkedin_url": "https://linkedin.com/in/ada",
        "website": "https://example.com",
        "city": "Berlin",
        "experience_years": 7,
        "company_founded_year": 1999,
        "company_linkedin_url": "https://www.linkedin.com/company/acme",
    }
    assert repo.results[0]["status"] == "ACCEPTED"
    assert repo.results[0]["validation_reason"] is None


def test_invalid_optional_values_are_dropped_not_rejected() -> None:
    outcome, repo = _process(
        {
            "Email": "ada@example.com",
            "Phone": "call me",
            "Site": "javascript:alert(1)",
            "City": "Berlin",
        },
        {"email": "Email", "phone": "Phone", "website": "Site", "city": "City"},
    )

    assert outcome == "ACCEPTED"
    assert repo.upserted is not None
    assert repo.upserted["profile"] == {"city": "Berlin"}
    assert repo.results[0]["status"] == "ACCEPTED"
    assert repo.results[0]["validation_reason"] == "phone_invalid_left_blank:website"


@pytest.mark.parametrize(
    ("phone", "stored"), [("9876543210", "+919876543210"), ("", None)]
)
def test_valid_or_blank_phone_imports_normalized(
    phone: str, stored: str | None
) -> None:
    outcome, repo = _process(
        {"Email": "ada@example.com", "Phone": phone},
        {"email": "Email", "phone": "Phone"},
    )
    assert outcome == "ACCEPTED"
    assert repo.upserted is not None
    assert repo.upserted["profile"] == {"phone": stored}
    assert repo.results[0]["validation_reason"] is None


@pytest.mark.parametrize("phone", ["12345", "987654321012", "abc"])
def test_invalid_phone_imports_lead_with_phone_blank_and_warning(phone: str) -> None:
    outcome, repo = _process(
        {"Email": "ada@example.com", "Phone": phone, "City": "Pune"},
        {"email": "Email", "phone": "Phone", "city": "City"},
    )
    assert outcome == "ACCEPTED"
    assert repo.upserted is not None
    assert repo.upserted["profile"] == {"city": "Pune"}
    assert repo.results[0]["status"] == "ACCEPTED"
    assert repo.results[0]["validation_reason"] == "phone_invalid_left_blank"


def test_unmapped_profile_columns_write_nothing() -> None:
    outcome, repo = _process(
        {"Email": "ada@example.com", "Phone": "+1 555 123 4567"}, {"email": "Email"}
    )

    assert outcome == "ACCEPTED"
    assert repo.upserted is not None
    assert repo.upserted["profile"] == {}


def test_existing_lead_row_reports_already_exists_without_warning() -> None:
    outcome, repo = _process(
        {"Email": "ada@example.com", "Phone": "nope"},
        {"email": "Email", "phone": "Phone"},
        existing=True,
    )

    assert outcome == "DUPLICATE"
    assert repo.results[0]["status"] == "DUPLICATE"
    assert repo.results[0]["validation_reason"] == "already_exists"


@pytest.mark.parametrize(
    ("row", "reason"),
    [
        ({"Email": ""}, "missing_email"),
        ({"Email": "not-an-email"}, "invalid_email"),
    ],
)
def test_bad_email_still_rejects_the_row(row: dict[str, str], reason: str) -> None:
    outcome, repo = _process(row, {"email": "Email"})

    assert outcome == "REJECTED"
    assert repo.upserted is None
    assert repo.results[0]["validation_reason"] == reason


def test_too_long_name_rejects_only_that_row() -> None:
    outcome, repo = _process(
        {"Email": "ada@example.com", "First": "n" * 201},
        {"email": "Email", "first_name": "First"},
    )

    assert outcome == "REJECTED"
    assert repo.upserted is None
    assert repo.results[0]["validation_reason"].startswith("invalid_field:First name")


# --- every data row has one visible outcome: cases (a)-(h) ------------------


class _DedupingRepo(_FakeImportRepo):
    """Emulates the leads table's unique email, so later rows can be duplicates."""

    def __init__(self, existing_emails: tuple[str, ...] = ()) -> None:
        super().__init__()
        self.ids = {email: uuid.uuid4() for email in existing_emails}
        self.job_update: dict[str, Any] = {}

    def upsert_lead(self, **kwargs: Any) -> tuple[uuid.UUID, bool]:
        email = kwargs["canonical_address"]
        if email in self.ids:
            return self.ids[email], False
        self.ids[email] = uuid.uuid4()
        return self.ids[email], True

    def list_result_record_ids(self, **_: Any) -> set[uuid.UUID]:
        return {r["lead_id"] for r in self.results if r.get("lead_id")}

    def update_progress(self, **kwargs: Any) -> None:
        self.job_update = kwargs

    def finalize_job(self, **kwargs: Any) -> None:
        self.job_update = kwargs


class _FakeStorage:
    def __init__(self, data: bytes) -> None:
        self.data = data

    def download_object(self, _key: str) -> bytes:
        return self.data


_WS = uuid.UUID("00000000-0000-0000-0000-000000000001")
_COUNTERS = ("processed_rows", "accepted_rows", "duplicate_rows", "rejected_rows")

# case -> (csv, expected [(row, status, reason code)], blank lines skipped)
_CASES: dict[str, tuple[str, list[tuple[int, str, str | None]], int]] = {
    "a_same_email_twice": (
        "email,first_name\na@x.com,A\nb@x.com,B\nA@X.com,A2\n",
        [(1, "ACCEPTED", None), (2, "ACCEPTED", None), (3, "DUPLICATE", "duplicate_in_file")],
        0,
    ),
    "b_invalid_email": (
        "email,first_name\na@x.com,A\nnot-an-email,B\nc@x.com,C\n",
        [(1, "ACCEPTED", None), (2, "REJECTED", "invalid_email"), (3, "ACCEPTED", None)],
        0,
    ),
    "c_missing_email": (
        "email,first_name\na@x.com,A\n,B\nc@x.com,C\n",
        [(1, "ACCEPTED", None), (2, "REJECTED", "missing_email"), (3, "ACCEPTED", None)],
        0,
    ),
    "d_existing_lead": (
        "email,first_name\na@x.com,A\nold@x.com,B\nc@x.com,C\n",
        [(1, "ACCEPTED", None), (2, "DUPLICATE", "already_exists"), (3, "ACCEPTED", None)],
        0,
    ),
    # Imported as a lead; the suppression is enforced at send time, not import time.
    "e_suppressed_address": (
        "email,first_name\nsuppressed@x.com,S\n",
        [(1, "ACCEPTED", None)],
        0,
    ),
    "f_no_trailing_newline": (
        "email,first_name\na@x.com,A\nb@x.com,B\nc@x.com,C",
        [(1, "ACCEPTED", None), (2, "ACCEPTED", None), (3, "ACCEPTED", None)],
        0,
    ),
    "g_blank_and_whitespace_lines": (
        "email,first_name\na@x.com,A\n\n   \nb@x.com,B\n\n",
        [(1, "ACCEPTED", None), (2, "ACCEPTED", None)],
        3,
    ),
    "h_bom_and_quoted_commas": (
        '﻿email,first_name\n"a@x.com","Doe, A"\nb@x.com,"two\nlines"\nc@x.com,C\n',
        [(1, "ACCEPTED", None), (2, "ACCEPTED", None), (3, "ACCEPTED", None)],
        0,
    ),
}


def _code(reason: str | None) -> str | None:
    return reason.split(":", 1)[0] if reason else None


def _bare_service() -> ImportService:
    service = ImportService.__new__(ImportService)
    service.settings = Settings.current()
    return service


@pytest.mark.parametrize("case", sorted(_CASES))
def test_worker_records_exactly_one_result_per_data_row(case: str) -> None:
    csv_text, expected, _ = _CASES[case]
    text = decode_csv_bytes(csv_text.encode("utf-8"))
    total = parse_csv_preview(text, settings=Settings.current()).total_rows
    service = _bare_service()
    repo = _DedupingRepo(("old@x.com",))
    service.repo = repo  # type: ignore[assignment]
    job: dict[str, Any] = {
        "mapping": {"columns": {"email": "email", "first_name": "first_name"}},
        "row_cursor": 0,
        "import_kind": "LEADS",
        "list_id": None,
        "initiator_id": uuid.uuid4(),
        "total_rows": total,
        **{name: 0 for name in _COUNTERS},
    }
    # One row per batch: a repeat is only detectable from what earlier batches recorded.
    for row in iter_csv_rows(text):
        service.process_batch(
            workspace_id=_WS, import_id=uuid.uuid4(), job=job, batch=[row], lease_owner="t"
        )
        job["row_cursor"] = repo.job_update["row_cursor"]
        job.update({name: repo.job_update[name] for name in _COUNTERS})

    got = [(r["row_number"], r["status"], _code(r["validation_reason"])) for r in repo.results]
    assert got == expected
    assert len(repo.results) == total
    assert job["accepted_rows"] + job["duplicate_rows"] + job["rejected_rows"] == total
    assert repo.job_update["status"] in ("COMPLETED", "COMPLETED_WITH_ERRORS")


def _preview(
    data: bytes,
    *,
    workspace_in_key: uuid.UUID = _WS,
    columns: dict[str, str] | None = None,
) -> Any:
    service = _bare_service()
    service.storage = _FakeStorage(data)  # type: ignore[assignment]
    return service.preview_import(
        WorkspaceContext(workspace_id=_WS, user_id=uuid.uuid4(), role_code="OWNER"),
        ImportCreateIn(
            storage_object_key=f"workspace/{workspace_in_key}/imports/x.csv",
            storage_object_version="1",
            storage_object_digest=hashlib.sha256(data).hexdigest(),
            import_kind="LEADS",
            mapping=ImportMappingIn(
                columns=columns or {"email": "email", "first_name": "first_name"}
            ),
        ),
    )


@pytest.mark.parametrize("case", sorted(_CASES))
def test_preview_lists_every_row_with_the_worker_outcome(case: str) -> None:
    csv_text, expected, blank_lines = _CASES[case]
    preview = _preview(csv_text.encode("utf-8"))

    # The preview never looks up existing leads, so those rows show as READY there.
    def as_preview(status: str, reason: str | None) -> tuple[str, str | None]:
        if status == "ACCEPTED" or reason == "already_exists":
            return "READY", None
        return status, reason

    assert [(r.row_number, r.status, _code(r.reason)) for r in preview.rows] == [
        (n, *as_preview(s, r)) for n, s, r in expected
    ]
    assert preview.total_rows == len(expected)
    assert preview.blank_lines_skipped == blank_lines
    assert sum(item.count for item in preview.summary) == preview.total_rows


def test_preview_warns_that_an_invalid_phone_will_be_left_blank() -> None:
    preview = _preview(
        b"email,phone\na@x.com,12345\nb@x.com,9876543210\n",
        columns={"email": "email", "phone": "phone"},
    )
    assert [(r.status, r.reason) for r in preview.rows] == [
        ("READY", "phone_invalid_left_blank"),
        ("READY", None),
    ]


def test_preview_rejects_a_file_from_another_workspace() -> None:
    with pytest.raises(AppError) as info:
        _preview(b"email\na@x.com\n", workspace_in_key=uuid.uuid4())
    assert info.value.status_code == 404


class _UploadStorage:
    def upload_object(self, key: str, *, content_type: str, data: bytes) -> Any:
        return SimpleNamespace(key=key, version="1", digest=hashlib.sha256(data).hexdigest())


@pytest.mark.parametrize(
    ("filename", "content_type", "accepted"),
    [
        ("leads.csv", "text/csv", True),
        ("LEADS.CSV", "application/vnd.ms-excel", True),  # Windows with Excel
        ("leads.csv", None, True),
        ("leads.txt", "text/plain", False),
        ("leads.xls", "application/vnd.ms-excel", False),
        ("leads.csv", "application/pdf", False),
        ("leads", "text/csv", False),
        (None, "text/csv", False),
    ],
)
def test_upload_accepts_only_csv_files(
    filename: str | None, content_type: str | None, accepted: bool
) -> None:
    """SCRUM-94: the server checks the name too; the browser's check can be skipped."""
    service = _bare_service()
    service.storage = _UploadStorage()  # type: ignore[assignment]

    def upload() -> Any:
        return service.create_upload(
            WorkspaceContext(workspace_id=_WS, user_id=uuid.uuid4(), role_code="OWNER"),
            content_type=content_type,
            filename=filename,
            data=b"email\na@x.com\n",
        )

    if accepted:
        assert upload().detected_total_rows == 1
        return
    with pytest.raises(AppError) as info:
        upload()
    assert info.value.status_code == 415
    assert "Only CSV files" in info.value.message
