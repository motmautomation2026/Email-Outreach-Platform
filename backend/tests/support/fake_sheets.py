"""An in-memory Google Sheets double for the sheet sync tests (no network).

Implements the SheetsClient protocol over `tabs: {title: rows}`, where rows are
lists of cell strings (row 1 = header). Understands exactly the A1 shapes the sync
uses: 'Tab'!1:1, 'Tab'!C2:C, 'Tab'!C5 and 'Tab'!A5:F5.

Grid limits are enforced like Google: `grids[title] = [rowCount, columnCount]`
(default on first touch: max(1000, rows) x max(26, widest row)). A value update
past the grid is rejected.

Dates are stored as ints (serial numbers) with their pattern in `number_formats`;
`styles` holds any other formatting (colour, dropdown). Both are keyed by
(tab, 0-based row, 0-based column).

`handle` serves the same state as the Sheets REST API and records every request in
`requests`, so tests can check what the real HttpSheetsClient sends.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any
from urllib.parse import unquote

import httpx

from app.modules.sheets_sync.google_client import SheetsError

_A1 = re.compile(r"^'((?:[^']|'')+)'!(?:(\d+):\d+|([A-Z]+)(\d+)(?::([A-Z]+)(\d+)?)?)$")


def col_index(letters: str) -> int:
    n = 0
    for ch in letters:
        n = n * 26 + ord(ch) - 64
    return n - 1


@dataclass
class FakeSheets:
    tabs: dict[str, list[list[Any]]] = field(default_factory=dict)
    fail_with: SheetsError | None = None
    calls: list[str] = field(default_factory=list)
    grids: dict[str, list[int]] = field(default_factory=dict)
    number_formats: dict[tuple[str, int, int], str] = field(default_factory=dict)
    styles: dict[tuple[str, int, int], str] = field(default_factory=dict)
    requests: list[tuple[str, str, dict[str, Any]]] = field(default_factory=list)

    def _grid(self, tab: str) -> list[int]:
        rows = self.tabs[tab]
        return self.grids.setdefault(
            tab, [max(1000, len(rows)), max(26, *(len(r) for r in rows), 0)]
        )

    def _beyond(self, a1: str, row_count: int, column_count: int) -> SheetsError:
        return SheetsError(
            "sheets_request_rejected",
            f"Google Sheets rejected the request: Invalid data[0]: Range ({a1}) "
            f"exceeds grid limits. Max rows: {row_count}, max columns: {column_count}",
        )

    def _parse(self, a1: str) -> tuple[str, re.Match[str]]:
        m = _A1.match(a1)
        assert m, f"unexpected range {a1}"
        return m.group(1).replace("''", "'"), m

    def _check(self, name: str) -> None:
        self.calls.append(name)
        if self.fail_with is not None:
            raise self.fail_with

    def sheet_titles(self, spreadsheet_id: str) -> list[str]:
        self._check("titles")
        return list(self.tabs)

    def get_ranges(
        self,
        spreadsheet_id: str,
        ranges: list[str],
        *,
        columns: bool,
        unformatted: bool = False,
    ) -> list[list[list[str]]]:
        self._check("get")
        out = []
        for a1 in ranges:
            tab, m = self._parse(a1)
            rows = self.tabs[tab]
            if m.group(2):  # a whole row, ROWS major
                row = rows[int(m.group(2)) - 1] if len(rows) >= int(m.group(2)) else []
                out.append([list(row)] if row else [])
                continue
            c, start = col_index(m.group(3)), int(m.group(4))
            values = [
                str(r[c] if c < len(r) else "")
                if unformatted
                else self._display(tab, i, c)
                for i, r in enumerate(rows[start - 1 :], start - 1)
            ]
            while values and values[-1] == "":  # Sheets trims trailing empties
                values.pop()
            out.append([values] if values else [])
        return out

    def _put(self, tab: str, r: int, c: int, value: Any) -> None:
        rows = self.tabs[tab]
        while len(rows) <= r:
            rows.append([])
        while len(rows[r]) <= c:
            rows[r].append("")
        rows[r][c] = value

    def _display(self, tab: str, r: int, c: int) -> str:
        line = self.tabs[tab][r]
        value = line[c] if c < len(line) else ""
        if isinstance(value, int) and self.number_formats.get((tab, r, c)) == (
            "dd-mmm-yyyy"
        ):
            return (date(1899, 12, 30) + timedelta(days=value)).strftime("%d-%b-%Y")
        return str(value)

    def update_ranges(
        self, spreadsheet_id: str, data: list[tuple[str, list[list[str | None]]]]
    ) -> None:
        self._check("update")
        for a1, _ in data:  # Google rejects the whole batch
            tab, m = self._parse(a1)
            row_count, column_count = self._grid(tab)
            last_col = col_index(m.group(5) or m.group(3))
            if int(m.group(4)) > row_count or last_col >= column_count:
                raise self._beyond(a1, row_count, column_count)
        for a1, values in data:
            tab, m = self._parse(a1)
            assert len(values) == 1
            for i, value in enumerate(values[0]):
                if value is not None:  # Google skips nulls
                    self._put(
                        tab, int(m.group(4)) - 1, col_index(m.group(3)) + i, value
                    )

    def write_dates(
        self, spreadsheet_id: str, sheet_id: int, cells: list[tuple[int, int, int]]
    ) -> None:
        self._check("dates")
        tab = list(self.tabs)[sheet_id]
        row_count, column_count = self._grid(tab)
        for row, col, serial in cells:
            assert row <= row_count and col < column_count
            self._put(tab, row - 1, col, serial)
            self.number_formats[(tab, row - 1, col)] = "dd-mmm-yyyy"

    def grid(self, spreadsheet_id: str, tab_name: str) -> tuple[int, int, int]:
        self._check("grid")
        if tab_name not in self.tabs:
            raise SheetsError("tab_missing", f'The tab "{tab_name}" was not found.')
        return (list(self.tabs).index(tab_name), *self._grid(tab_name))

    def grow(
        self, spreadsheet_id: str, sheet_id: int, dimension: str, size: int, count: int
    ) -> None:
        self._check(f"grow_{dimension.lower()}")
        tab = list(self.tabs)[sheet_id]
        grid = self._grid(tab)
        axis = 0 if dimension == "ROWS" else 1
        assert count > 0 and size == grid[axis], "only ever grow at the end"
        for (t, r, c), style in list(self.styles.items()):  # inheritFromBefore
            if t == tab and (r, c)[axis] == size - 1:
                for i in range(size, size + count):
                    self.styles[(t, i, c) if axis == 0 else (t, r, i)] = style
        grid[axis] += count

    def handle(self, request: httpx.Request) -> httpx.Response:
        """httpx.MockTransport handler: the REST calls the sync may make. Any other
        request, or any other batchUpdate operation, fails the test."""
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        body = json.loads(request.content) if request.content else {}
        path = unquote(request.url.path)
        self.requests.append((request.method, path, body))
        params = request.url.params
        if path.endswith("/values:batchGet"):
            lines = self.get_ranges(
                "",
                params.get_list("ranges"),
                columns=params["majorDimension"] == "COLUMNS",
                unformatted=params["valueRenderOption"] == "UNFORMATTED_VALUE",
            )
            return httpx.Response(
                200, json={"valueRanges": [{"values": v} for v in lines]}
            )
        if path.endswith("/values:batchUpdate"):
            assert body["valueInputOption"] == "RAW"
            self.update_ranges("", [(d["range"], d["values"]) for d in body["data"]])
            return httpx.Response(200, json={})
        if path.endswith(":batchUpdate"):
            for op in body["requests"]:
                ((name, args),) = op.items()
                if name == "insertDimension":
                    r = args["range"]
                    assert args["inheritFromBefore"] is True
                    start, end = r["startIndex"], r["endIndex"]
                    self.grow("", r["sheetId"], r["dimension"], start, end - start)
                else:
                    assert name == "updateCells", name
                    at = args["start"]
                    serial = args["rows"][0]["values"][0]["userEnteredValue"]
                    self.write_dates(
                        "",
                        at["sheetId"],
                        [
                            (
                                at["rowIndex"] + 1,
                                at["columnIndex"],
                                serial["numberValue"],
                            )
                        ],
                    )
            return httpx.Response(200, json={})
        assert request.method == "GET" and "values" not in path, path
        sheets = []
        for i, title in enumerate(self.tabs):
            rows, cols = self._grid(title)
            grid = {"rowCount": rows, "columnCount": cols}
            sheets.append(
                {"properties": {"sheetId": i, "title": title, "gridProperties": grid}}
            )
        return httpx.Response(200, json={"sheets": sheets})

    def cell(self, tab: str, row: int, header: str) -> str:
        """Text shown at sheet row `row` (1-based) under `header`."""
        return self._display(tab, row - 1, self.tabs[tab][0].index(header))
