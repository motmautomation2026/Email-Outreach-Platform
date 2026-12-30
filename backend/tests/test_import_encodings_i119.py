"""Lead import files in the encodings Excel really writes (I-119).

The fixtures are the exact bytes: "CSV UTF-8", "CSV (Comma delimited)" (Windows-1252)
and "Unicode Text" (UTF-16, tab separated).
"""

from __future__ import annotations

import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.api.deps import WorkspaceContext
from app.core.config import Settings
from app.core.errors import AppError
from app.modules.imports.csv_parsing import (
    decode_csv_bytes,
    iter_csv_rows,
    parse_csv_preview,
)
from app.modules.imports.service import ImportService

FILES = Path(__file__).parent / "fixtures" / "import_encodings"
TEXT_FILES = [
    "utf8.csv",
    "utf8_bom.csv",
    "windows_1252.csv",
    "utf16_le_tabs.csv",
    "utf16_be_commas.csv",
]
ROWS = [
    {"Email": "francois@example.com", "First name": "François", "Company": "Café Zoë"},
    {"Email": "muller@example.com", "First name": "Müller", "Company": "Straße GmbH"},
    {"Email": "jose@example.com", "First name": "José", "Company": "Año – 100 €"},
]


class _Storage:
    def __init__(self) -> None:
        self.data = b""

    def upload_object(self, key: str, *, content_type: str, data: bytes):
        self.data = data
        return SimpleNamespace(key=key, version="1", digest="d" * 64)


@pytest.mark.parametrize("name", TEXT_FILES)
def test_upload_and_worker_read_the_same_names(name: str) -> None:
    storage = _Storage()
    service = ImportService(None, settings=Settings.current(), storage=storage)  # type: ignore[arg-type]
    context = WorkspaceContext(uuid.uuid4(), uuid.uuid4(), "OWNER")

    out = service.create_upload(
        context,
        content_type="text/csv",
        filename=name,
        data=(FILES / name).read_bytes(),
    )

    assert out.headers == ["Email", "First name", "Company"]
    assert out.sample_rows == ROWS and out.detected_total_rows == 3
    # The worker decodes the stored bytes again.
    assert [row for _, row in iter_csv_rows(decode_csv_bytes(storage.data))] == ROWS


@pytest.mark.parametrize(
    "data",
    [
        (FILES / "xlsx_renamed.csv").read_bytes(),
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR",
        b"Email,Name\na@x.com,\x81\x8d\n",  # bytes no Windows-1252 text contains
        b"Email\x00,Name\n",
        b"\xff\xfeE",  # UTF-16 cut in the middle of a character
        "Email,Name\n".encode("utf-16-le"),  # no byte order mark
    ],
)
def test_binary_files_are_refused_with_a_clear_message(data: bytes) -> None:
    with pytest.raises(AppError) as info:
        decode_csv_bytes(data)
    assert info.value.status_code == 422 and info.value.code == "invalid_csv"
    assert "not a text file" in info.value.message


def test_commas_win_over_a_tab_inside_a_header() -> None:
    text = "Email,First\tname,Company\na@x.com,Ada,Acme\n"
    preview = parse_csv_preview(text, settings=Settings.current())
    assert preview.headers == ["Email", "First\tname", "Company"]


def test_old_mac_line_endings_are_read_not_a_server_error() -> None:
    text = decode_csv_bytes("Email,Name\ra@x.com,José\rb@x.com,Ada\r".encode("cp1252"))
    assert parse_csv_preview(text, settings=Settings.current()).total_rows == 2
    assert [row["Name"] for _, row in iter_csv_rows(text)] == ["José", "Ada"]
