"""Apply a differ Plan to the tab in batches (ADR-0024 D6).

Writes values only, plus the number format of date cells. Rows and columns are added
only past the end of the grid, never between existing ones.
"""

from __future__ import annotations

from datetime import date

from app.modules.sheets_sync.catalogue import column_letter, quote_tab
from app.modules.sheets_sync.differ import Layout, Plan
from app.modules.sheets_sync.google_client import SheetsClient
from app.modules.sheets_sync.rows import CellValue, date_serial

# Keep each request well under Google's ~2 MB recommended payload.
UPDATE_CHUNK = 1000
APPEND_CHUNK = 500


def _text_or_skip(value: CellValue) -> str | None:
    """None (skipped by Google) for blanks, so a new row keeps whatever its team
    cells already hold, and for dates, which write_dates() writes."""
    return value if isinstance(value, str) and value else None


def write_plan(
    client: SheetsClient,
    spreadsheet_id: str,
    tab_name: str,
    layout: Layout,
    plan: Plan,
    campaign_header: str,
) -> None:
    tab = quote_tab(tab_name)
    data: list[tuple[str, list[list[str | None]]]] = []
    dates: list[tuple[int, int, int]] = []
    for row, col, value in plan.updates:
        if isinstance(value, date):
            dates.append((row, col, date_serial(value)))
        else:
            data.append((f"{tab}!{column_letter(col)}{row}", [[value]]))
    new_rows = list(zip(plan.append_rows, plan.appends, strict=True))
    for row, values in new_rows:
        dates += [
            (row, col, date_serial(v))
            for col, v in enumerate(values)
            if isinstance(v, date)
        ]

    sheet_id = 0
    if new_rows or dates:
        sheet_id, row_count, column_count = client.grid(spreadsheet_id, tab_name)
        if new_rows:
            # Grow first, so a grid error writes nothing.
            if layout.width > column_count:
                client.grow(
                    spreadsheet_id,
                    sheet_id,
                    "COLUMNS",
                    column_count,
                    layout.width - column_count,
                )
            last_row = plan.append_rows[-1]
            if last_row > row_count:
                client.grow(
                    spreadsheet_id, sheet_id, "ROWS", row_count, last_row - row_count
                )
    if new_rows and plan.write_campaign_header:
        cell = f"{tab}!{column_letter(layout.campaign_col)}1"
        client.update_ranges(spreadsheet_id, [(cell, [[campaign_header]])])
    for start in range(0, len(data), UPDATE_CHUNK):
        client.update_ranges(spreadsheet_id, data[start : start + UPDATE_CHUNK])
    last = column_letter(layout.width - 1)
    for start in range(0, len(new_rows), APPEND_CHUNK):
        client.update_ranges(
            spreadsheet_id,
            [
                (f"{tab}!A{row}:{last}{row}", [[_text_or_skip(v) for v in values]])
                for row, values in new_rows[start : start + APPEND_CHUNK]
            ],
        )
    # Last: if this fails, the rows are found by email next run and get their dates.
    for start in range(0, len(dates), UPDATE_CHUNK):
        client.write_dates(
            spreadsheet_id, sheet_id, dates[start : start + UPDATE_CHUNK]
        )
