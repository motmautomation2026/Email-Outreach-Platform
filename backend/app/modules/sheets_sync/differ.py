"""Pure differ: live tab + Outly's rows -> cell updates and appends (ADR-0024 D2/D6).

Rows are located by (email, campaign) on every run, so sorting or moving rows is
harmless. Nothing here deletes a row or writes a team-owned or skipped column.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo

from app.modules.sheets_sync.catalogue import TEAM, campaign_cell, short_campaign_id
from app.modules.sheets_sync.rows import LeadFacts, field_value, status_rank


@dataclass(frozen=True)
class Layout:
    """Where things are in the live tab. Column indexes are 0-based."""

    email_col: int
    campaign_col: int
    campaign_col_exists: bool
    written: dict[int, str]  # column -> Outly target (never email, team or skipped)
    width: int


@dataclass
class Plan:
    updates: list[tuple[int, int, str]] = field(
        default_factory=list
    )  # (sheet row, col, value)
    appends: list[list[str]] = field(default_factory=list)
    write_campaign_header: bool = False
    matched: int = 0


def header_positions(headers: list[str]) -> dict[str, int]:
    positions: dict[str, int] = {}
    for i, h in enumerate(headers):
        if h.strip() and h not in positions:
            positions[h] = i
    return positions


def missing_headers(headers: list[str], mapping: dict[str, str | None]) -> list[str]:
    """Mapped (written) headers that are no longer in the header row."""
    present = header_positions(headers)
    return [h for h, t in mapping.items() if t not in (None, TEAM) and h not in present]


def build_layout(
    headers: list[str], mapping: dict[str, str | None], campaign_header: str
) -> Layout:
    """Call only after missing_headers() is empty."""
    pos = header_positions(headers)
    email_col = next(pos[h] for h, t in mapping.items() if t == "email")
    exists = campaign_header in pos
    campaign_col = pos[campaign_header] if exists else len(headers)
    written = {
        pos[h]: t
        for h, t in mapping.items()
        if t is not None and t not in (TEAM, "email")
    }
    return Layout(
        email_col, campaign_col, exists, written, max(len(headers), campaign_col + 1)
    )


def needed_columns(layout: Layout) -> list[int]:
    cols = {layout.email_col, *layout.written}
    if layout.campaign_col_exists:
        cols.add(layout.campaign_col)
    return sorted(cols)


def _should_write(target: str, current: str, new: str) -> bool:
    if target == "status":
        if not current.strip():
            return True
        old, rank = status_rank(current), status_rank(new)
        # A value outside Outly's vocabulary ("Meeting booked") is the team's: keep it.
        return old is not None and rank is not None and rank > old
    # Never blank a non-empty cell (e.g. CLICKED, or a field cleared in Outly).
    return new != "" and new != current


def diff(
    layout: Layout,
    columns: dict[int, list[str]],
    leads: Iterable[LeadFacts],
    *,
    campaign_id: object,
    campaign_name: str,
    tz: ZoneInfo,
) -> Plan:
    """`columns[c][i]` is the text of column c in sheet row i + 2 ("" past the end)."""

    def cell(col: int, i: int) -> str:
        values = columns.get(col, [])
        return values[i] if i < len(values) else ""

    tag = f"[{short_campaign_id(campaign_id)}]"
    rows_in_sheet = max((len(v) for v in columns.values()), default=0)
    index: dict[str, int] = {}
    if layout.campaign_col_exists:
        for i in range(rows_in_sheet):
            key = cell(layout.email_col, i).strip().lower()
            if key and tag in cell(layout.campaign_col, i) and key not in index:
                index[key] = i

    plan = Plan(write_campaign_header=not layout.campaign_col_exists)
    seen: set[str] = set()
    for lead in leads:
        key = lead.email.strip().lower()
        if key in seen:
            continue
        seen.add(key)
        found = index.get(key)
        if found is None:
            row = [""] * layout.width
            row[layout.email_col] = lead.email
            row[layout.campaign_col] = campaign_cell(campaign_name, campaign_id)
            for col, target in layout.written.items():
                row[col] = field_value(lead, target, tz)
            plan.appends.append(row)
            continue
        plan.matched += 1
        for col, target in layout.written.items():
            new = field_value(lead, target, tz)
            if _should_write(target, cell(col, found), new):
                plan.updates.append((found + 2, col, new))
    return plan
