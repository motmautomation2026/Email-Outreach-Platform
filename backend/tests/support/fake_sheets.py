"""An in-memory Google Sheets double for the sheet sync tests (no network).

Implements the SheetsClient protocol over `tabs: {title: rows}`, where rows are
lists of cell strings (row 1 = header). Understands exactly the A1 shapes the sync
uses: 'Tab'!1:1, 'Tab'!C2:C, 'Tab'!C5 and 'Tab'!A1 (append).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from app.modules.sheets_sync.google_client import SheetsError

_A1 = re.compile(r"^'((?:[^']|'')+)'!(?:(\d+):\d+|([A-Z]+)(\d+)(?::([A-Z]+))?)$")


def col_index(letters: str) -> int:
    n = 0
    for ch in letters:
        n = n * 26 + ord(ch) - 64
    return n - 1


@dataclass
class FakeSheets:
    tabs: dict[str, list[list[str]]] = field(default_factory=dict)
    fail_with: SheetsError | None = None
    calls: list[str] = field(default_factory=list)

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
        self, spreadsheet_id: str, ranges: list[str], *, columns: bool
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
            values = [r[c] if c < len(r) else "" for r in rows[start - 1 :]]
            while values and values[-1] == "":  # Sheets trims trailing empties
                values.pop()
            out.append([values] if values else [])
        return out

    def update_ranges(
        self, spreadsheet_id: str, data: list[tuple[str, list[list[str]]]]
    ) -> None:
        self._check("update")
        for a1, values in data:
            tab, m = self._parse(a1)
            rows = self.tabs[tab]
            r, c = int(m.group(4)) - 1, col_index(m.group(3))
            while len(rows) <= r:
                rows.append([])
            while len(rows[r]) <= c:
                rows[r].append("")
            rows[r][c] = values[0][0]

    def append_rows(
        self, spreadsheet_id: str, range_: str, rows: list[list[str]]
    ) -> None:
        self._check("append")
        tab, _ = self._parse(range_)
        self.tabs[tab].extend([list(r) for r in rows])

    def cell(self, tab: str, row: int, header: str) -> str:
        """Value at sheet row `row` (1-based) under `header`."""
        c = self.tabs[tab][0].index(header)
        line = self.tabs[tab][row - 1]
        return line[c] if c < len(line) else ""
