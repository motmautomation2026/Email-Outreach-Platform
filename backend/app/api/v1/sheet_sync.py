"""Campaign → Google Sheets sync (ADR-0024).

View: product.read; change: campaigns.draft.
"""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.api.deps import WorkspaceContext, get_db
from app.core.permissions import require_permission
from app.modules.sheets_sync.schemas import (
    SheetSyncOut,
    SheetSyncPreviewIn,
    SheetSyncPreviewOut,
    SheetSyncSaveIn,
)
from app.modules.sheets_sync.service import SheetSyncService

router = APIRouter()
_BASE = "/campaigns/{campaign_id}/sheet-sync"


@router.get(_BASE, response_model=SheetSyncOut)
def get_sheet_sync(
    campaign_id: UUID,
    context: WorkspaceContext = Depends(require_permission("product.read")),
    db: Session = Depends(get_db),
) -> SheetSyncOut:
    return SheetSyncService(db).get(context, campaign_id)


@router.get(f"{_BASE}/custom-fields", response_model=list[str])
def list_sheet_sync_custom_fields(
    campaign_id: UUID,
    context: WorkspaceContext = Depends(require_permission("product.read")),
    db: Session = Depends(get_db),
) -> list[str]:
    """Lead custom-field keys of the campaign's enrolled leads, for the mapping."""
    return SheetSyncService(db).custom_fields(context, campaign_id)


@router.post(f"{_BASE}/preview", response_model=SheetSyncPreviewOut)
def preview_sheet_sync(
    campaign_id: UUID,
    payload: SheetSyncPreviewIn,
    context: WorkspaceContext = Depends(require_permission("campaigns.draft")),
    db: Session = Depends(get_db),
) -> SheetSyncPreviewOut:
    """Check access to the tab and suggest a column mapping. Writes nothing."""
    return SheetSyncService(db).preview(context, campaign_id, payload)


@router.put(_BASE, response_model=SheetSyncOut)
def save_sheet_sync(
    campaign_id: UUID,
    payload: SheetSyncSaveIn,
    context: WorkspaceContext = Depends(require_permission("campaigns.draft")),
    db: Session = Depends(get_db),
) -> SheetSyncOut:
    """Save the mapping and (re)start the sync; it runs right away."""
    return SheetSyncService(db).save(context, campaign_id, payload)


@router.post(f"{_BASE}/sync-now", response_model=SheetSyncOut)
def sync_sheet_now(
    campaign_id: UUID,
    context: WorkspaceContext = Depends(require_permission("campaigns.draft")),
    db: Session = Depends(get_db),
) -> SheetSyncOut:
    return SheetSyncService(db).sync_now(context, campaign_id)


@router.post(f"{_BASE}/stop", response_model=SheetSyncOut)
def stop_sheet_sync(
    campaign_id: UUID,
    context: WorkspaceContext = Depends(require_permission("campaigns.draft")),
    db: Session = Depends(get_db),
) -> SheetSyncOut:
    return SheetSyncService(db).stop(context, campaign_id)
