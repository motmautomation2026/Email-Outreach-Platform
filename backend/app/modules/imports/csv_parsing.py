from __future__ import annotations

import codecs
import csv
import io
from collections.abc import Iterator
from dataclasses import dataclass

from app.core.config import Settings
from app.core.errors import AppError


@dataclass(frozen=True)
class ParsedCsvPreview:
    headers: list[str]
    sample_rows: list[dict[str, str]]
    total_rows: int
    warnings: list[str]
    # Truly empty / whitespace-only lines: never numbered or imported, only counted.
    blank_lines_skipped: int = 0


def decode_csv_bytes(data: bytes) -> str:
    """Decode the encodings Excel writes: UTF-8 (with or without BOM), UTF-16 with a
    BOM ("Unicode Text"), else Windows-1252 ("CSV (Comma delimited)").

    Binary data is refused: it holds NUL characters, or bytes that no Windows-1252
    text contains.
    """
    # shortcut: any other 8-bit code page (Cyrillic, Mac Roman) is read as Windows-1252
    # and shows wrong letters in the preview; add an encoding choice if that comes up.
    try:
        if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
            text = data.decode("utf-16")
        else:
            try:
                text = data.decode("utf-8-sig")
            except UnicodeDecodeError:
                text = data.removeprefix(codecs.BOM_UTF8).decode("cp1252")
    except UnicodeDecodeError as exc:
        raise _not_text() from exc
    if "\x00" in text:
        raise _not_text()
    return text


def _not_text() -> AppError:
    return AppError(
        "invalid_csv",
        "This is not a text file we can read. In Excel or Google Sheets, save or "
        "download the sheet as CSV and upload that file.",
        status_code=422,
    )


def _csv_reader(text: str) -> csv.reader:
    """Comma separated, or tab separated as Excel's "Unicode Text" is."""
    header = text.partition("\n")[0]
    delimiter = "\t" if header.count("\t") > header.count(",") else ","
    # newline="": the csv module handles every line ending, old Mac "\r" included.
    return csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)


def _clean_row(row: list[str]) -> bool:
    """True if this csv.reader row is a real data row (not a blank line)."""
    return bool(row) and not (len(row) == 1 and row[0].strip() == "")


def _row_to_dict(headers: list[str], row: list[str]) -> dict[str, str]:
    return {headers[i]: (row[i] if i < len(row) else "") for i in range(len(headers))}


def _read_headers(reader: csv.reader, settings: Settings) -> list[str]:
    try:
        raw_headers = next(reader)
    except StopIteration as exc:
        raise AppError("invalid_csv", "File is empty", status_code=422) from exc

    headers = [h.strip() for h in raw_headers]
    if not headers or any(not h for h in headers):
        raise AppError(
            "invalid_csv", "File must have a non-empty header row", status_code=422
        )
    if len(headers) > settings.import_max_columns:
        raise AppError("invalid_csv", "File has too many columns", status_code=422)
    if len(set(headers)) != len(headers):
        raise AppError(
            "invalid_csv", "File has duplicate column headers", status_code=422
        )
    return headers


def parse_csv_preview(text: str, *, settings: Settings) -> ParsedCsvPreview:
    """One bounded streaming pass: headers, a sample, and a strict row count.

    Used both at upload time (to build the preview) and again at confirm time
    (to re-derive total_rows/headers from the actual stored bytes rather than
    trusting anything the client echoed back). Aborts as soon as the row
    count, column count, or a field length exceeds the configured bound, so a
    huge or malicious file is rejected cheaply rather than fully ingested.
    """
    reader = _csv_reader(text)
    headers = _read_headers(reader, settings)

    sample_rows: list[dict[str, str]] = []
    warnings: list[str] = []
    total_rows = 0
    blank_lines_skipped = 0
    for row in reader:
        if not _clean_row(row):
            blank_lines_skipped += 1
            continue
        total_rows += 1
        if total_rows > settings.import_max_rows:
            raise AppError(
                "invalid_csv",
                f"File exceeds the maximum of {settings.import_max_rows} rows",
                status_code=422,
            )
        if len(row) > len(headers):
            warnings.append(
                f"Row {total_rows} has more columns than headers; extra values ignored"
            )
        for cell in row:
            if len(cell) > settings.import_max_field_chars:
                raise AppError(
                    "invalid_csv",
                    f"Row {total_rows} has a field longer than "
                    f"{settings.import_max_field_chars} characters",
                    status_code=422,
                )
        if len(sample_rows) < settings.import_preview_row_limit:
            sample_rows.append(_row_to_dict(headers, row))

    return ParsedCsvPreview(
        headers=headers,
        sample_rows=sample_rows,
        total_rows=total_rows,
        warnings=warnings,
        blank_lines_skipped=blank_lines_skipped,
    )


def iter_csv_rows(
    text: str, *, start_row: int = 0
) -> Iterator[tuple[int, dict[str, str]]]:
    """Yield (1-indexed row_number, row-as-dict) pairs after `start_row`.

    `start_row` is the durable `import_jobs.row_cursor` checkpoint: a
    redelivered/resumed worker task re-opens the file from byte zero but
    skips every row already recorded in import_row_results, so it never
    reprocesses (and never duplicates) a row that already has a result.
    """
    reader = _csv_reader(text)
    try:
        headers = [h.strip() for h in next(reader)]
    except StopIteration:
        return
    row_number = 0
    for row in reader:
        if not _clean_row(row):
            continue
        row_number += 1
        if row_number <= start_row:
            continue
        yield row_number, _row_to_dict(headers, row)
