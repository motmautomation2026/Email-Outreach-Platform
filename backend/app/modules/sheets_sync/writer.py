"""Apply a differ Plan to the tab in batches (ADR-0024 D6). Updates and appends only."""

from __future__ import annotations

from app.modules.sheets_sync.catalogue import column_letter, quote_tab
from app.modules.sheets_sync.differ import Layout, Plan
from app.modules.sheets_sync.google_client import SheetsClient

# Keep each request well under Google's ~2 MB recommended payload.
UPDATE_CHUNK = 1000
APPEND_CHUNK = 500


def write_plan(
    client: SheetsClient,
    spreadsheet_id: str,
    tab_name: str,
    layout: Layout,
    plan: Plan,
    campaign_header: str,
) -> None:
    tab = quote_tab(tab_name)
    if plan.appends:
        # Sheets never auto-grows columns: grow before the header so a grid error
        # writes nothing. Rows need no check: values.append (INSERT_ROWS) adds them.
        # Updates only touch matched rows under existing headers, so stay in the grid.
        sheet_id, _, column_count = client.grid(spreadsheet_id, tab_name)
        if layout.width > column_count:
            client.append_columns(spreadsheet_id, sheet_id, layout.width - column_count)
    if plan.appends and plan.write_campaign_header:
        cell = f"{tab}!{column_letter(layout.campaign_col)}1"
        client.update_ranges(spreadsheet_id, [(cell, [[campaign_header]])])
    for start in range(0, len(plan.updates), UPDATE_CHUNK):
        chunk = plan.updates[start : start + UPDATE_CHUNK]
        client.update_ranges(
            spreadsheet_id,
            [
                (f"{tab}!{column_letter(col)}{row}", [[value]])
                for row, col, value in chunk
            ],
        )
    for start in range(0, len(plan.appends), APPEND_CHUNK):
        client.append_rows(
            spreadsheet_id, f"{tab}!A1", plan.appends[start : start + APPEND_CHUNK]
        )
