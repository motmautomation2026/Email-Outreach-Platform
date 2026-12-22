from __future__ import annotations

from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field, field_validator, model_validator

from app.schemas.bulk import MAX_BULK_ITEMS


class ErasureConfirmIn(BaseModel):
    """The user must type the item's name (see ErasureService for what that is per
    item). It is compared server-side, so a script cannot skip the confirmation."""

    confirm: str = Field(min_length=1, max_length=400)


class ErasureOut(BaseModel):
    operation: str
    target_id: UUID
    details: dict[str, Any]
    #: Stored files that could not be removed right now. The database change is
    #: committed either way; a retry of the same request removes leftovers.
    files_pending_cleanup: int = 0


class ErasureBulkIn(BaseModel):
    """Several archived items at once. Names can't be typed per item here, so the
    confirmation is one fixed word, compared server-side like the single-item one."""

    ids: list[UUID] = Field(min_length=1, max_length=MAX_BULK_ITEMS)
    confirm: str = Field(min_length=1, max_length=400)

    @field_validator("ids")
    @classmethod
    def _no_duplicates(cls, ids: list[UUID]) -> list[UUID]:
        if len(set(ids)) != len(ids):
            raise ValueError("Each id may appear only once per request")
        return ids


#: One bulk delete of leads (I-86). Each lead runs the single-delete command in its
#: own savepoint; above this the request would hold too many locks for too long.
MAX_BULK_DELETE_IDS = 1000


class LeadDeleteFilter(BaseModel):
    """The Leads page filter, resolved on the server inside the caller's workspace."""

    q: str | None = Field(default=None, max_length=100)
    status: Literal["ACTIVE", "ARCHIVED", "ALL"] = "ACTIVE"
    list_id: UUID | None = None


class LeadBulkDeleteIn(BaseModel):
    """Either `ids` or `filter`. `dry_run` only counts (for the confirm dialog); a
    real run needs the fixed confirmation word, compared server-side."""

    ids: list[UUID] | None = Field(
        default=None, min_length=1, max_length=MAX_BULK_DELETE_IDS
    )
    filter: LeadDeleteFilter | None = None
    confirm: str | None = Field(default=None, max_length=400)
    #: The `matched` the user confirmed (from the dry run); a real run is refused
    #: with 409 if the server now counts a different number.
    expected_count: int | None = Field(default=None, ge=0, le=MAX_BULK_DELETE_IDS)
    dry_run: bool = False

    @field_validator("ids")
    @classmethod
    def _unique(cls, ids: list[UUID] | None) -> list[UUID] | None:
        return list(dict.fromkeys(ids)) if ids else ids

    @model_validator(mode="after")
    def _one_target(self) -> LeadBulkDeleteIn:
        if (self.ids is None) == (self.filter is None):
            raise ValueError("Send either ids or filter")
        if not self.dry_run and self.expected_count is None:
            raise ValueError("expected_count is required to delete")
        return self


class LeadBulkDeleteOut(BaseModel):
    dry_run: bool
    matched: int
    #: Matched leads enrolled (and not stopped) in a RUNNING, PAUSED or SCHEDULED
    #: campaign: their unsent emails are cancelled.
    in_active_campaigns: int
    deleted: int
    skipped: int
    #: reason -> count: already_deleted, not_found, send_in_flight, in_use, busy, ...
    skipped_reasons: dict[str, int]
