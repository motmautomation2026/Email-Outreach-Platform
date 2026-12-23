from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field


class TemplateCreateIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    subject: str = Field(min_length=1, max_length=500)
    body_html: str = Field(default="", max_length=200_000)
    preheader: str | None = Field(default=None, max_length=255)
    mode: Literal["STANDARD"] = "STANDARD"


class TemplateUpdateIn(BaseModel):
    expected_version: int = Field(ge=1)
    name: str | None = Field(default=None, min_length=1, max_length=200)
    subject: str | None = Field(default=None, min_length=1, max_length=500)
    body_html: str | None = Field(default=None, max_length=200_000)
    # "" clears the pre-header; None leaves it unchanged.
    preheader: str | None = Field(default=None, max_length=255)


class TemplateDuplicateIn(BaseModel):
    name: str | None = Field(default=None, max_length=200)


class TemplateArchiveIn(BaseModel):
    expected_version: int = Field(ge=1)


class TemplatePreviewIn(BaseModel):
    subject: str = Field(min_length=1, max_length=500)
    body_html: str = Field(default="", max_length=200_000)
    preheader: str | None = Field(default=None, max_length=255)
    lead_id: UUID | None = None
    sample_data: dict[str, Any] | None = None
    # A sequence step's editor mode (I-99): "VISUAL" renders wide images as
    # blocks, as the send does. None (a template) renders the body as written.
    editor_mode: Literal["VISUAL", "HTML"] | None = None


class TemplatePreviewOut(BaseModel):
    subject: str
    body_html: str
    # Rendered pre-header text ("" when none); returned separately so the UI can
    # show it as inbox preview text rather than as body content.
    preheader: str = ""
    detected_variables: list[str]
    missing_variables: list[str]
    # The plain-text part sent with the HTML (ADR-0025).
    text_body: str = ""
    # What the safety sanitizer removed from body_html, e.g. "1 script"; it is
    # removed the same way when the body is saved.
    removed_content: list[str] = Field(default_factory=list)


class TemplateVersionOut(BaseModel):
    id: UUID
    template_id: UUID
    revision: int
    subject: str
    body_html: str
    preheader: str | None = None
    variable_schema: dict[str, Any]
    content_digest: str
    renderer_version: int
    created_at: datetime


class TemplateListItem(BaseModel):
    id: UUID
    workspace_id: UUID
    name: str
    current_version_id: UUID | None = None
    mode: str
    archived_at: datetime | None = None
    version: int
    created_at: datetime
    updated_at: datetime
    current_revision: int | None = None
    subject: str | None = None


class TemplatePage(BaseModel):
    items: list[TemplateListItem]
    next_cursor: str | None = None


class TemplateDetailOut(BaseModel):
    id: UUID
    workspace_id: UUID
    name: str
    current_version_id: UUID | None = None
    mode: str
    archived_at: datetime | None = None
    version: int
    created_at: datetime
    updated_at: datetime
    current_revision: int | None = None
    subject: str
    body_html: str
    preheader: str | None = None
    variable_schema: dict[str, Any] = Field(default_factory=dict)
    content_digest: str
    renderer_version: int
    version_created_at: datetime | None = None
