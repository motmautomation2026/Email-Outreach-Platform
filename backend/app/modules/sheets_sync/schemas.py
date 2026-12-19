from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field, field_validator


class SheetSyncPreviewIn(BaseModel):
    spreadsheet: str = Field(
        min_length=1, max_length=2000, description="Sheets URL or bare ID"
    )
    tab_name: str = Field(min_length=1, max_length=100)


class SheetSyncSaveIn(SheetSyncPreviewIn):
    #: {sheet header: catalogue field id | "custom:<key>" | "team" | null (skip)}
    column_mapping: dict[str, str | None] = Field(max_length=200)

    @field_validator("column_mapping")
    @classmethod
    def _header_lengths(cls, value: dict[str, str | None]) -> dict[str, str | None]:
        if any(not 1 <= len(h) <= 200 for h in value):
            raise ValueError("column headers must be 1-200 characters")
        return value


class HeaderSuggestionOut(BaseModel):
    header: str
    column: str
    suggestion: str | None


class SheetSyncPreviewOut(BaseModel):
    spreadsheet_id: str
    tab_name: str
    headers: list[HeaderSuggestionOut]
    suggested_mapping: dict[str, str | None]
    unmapped: list[str]
    email_column_found: bool
    campaign_column_header: str
    campaign_column_exists: bool


class SheetSyncRunOut(BaseModel):
    started_at: datetime
    finished_at: datetime
    rows_added: int
    rows_updated: int
    error_code: str | None


class SheetSyncConfigOut(BaseModel):
    id: UUID
    campaign_id: UUID
    spreadsheet_id: str
    tab_name: str
    column_mapping: dict[str, str | None]
    campaign_column_header: str
    status: str
    last_synced_at: datetime | None
    next_sync_at: datetime | None
    last_error_code: str | None
    last_error_message: str | None
    last_row_count: int
    syncing: bool
    version: int


class CatalogueFieldOut(BaseModel):
    id: str
    header: str


class SheetSyncOut(BaseModel):
    configured: bool
    service_account_email: str | None
    sync: SheetSyncConfigOut | None
    recent_runs: list[SheetSyncRunOut]
    field_catalogue: list[CatalogueFieldOut]
    team_owned_defaults: list[str]
