from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.api.deps import WorkspaceContext, get_db
from app.core.permissions import require_permission
from app.modules.erasure.service import ErasureService
from app.schemas.bulk import BulkActionOut
from app.schemas.erasure import (
    ErasureBulkIn,
    ErasureConfirmIn,
    ErasureOut,
    LeadBulkDeleteIn,
    LeadBulkDeleteOut,
)

router = APIRouter()

# Every route is POST with the confirmation in the body: a name or an email
# address must not end up in a URL (access logs, browser history), and the
# database commands re-check workspace.manage (ADMIN/OWNER) on their own.
_Admin = Depends(require_permission("workspace.manage"))
# Deleting the whole workspace is stricter than erasing one resource in it --
# reuses the existing OWNER-only "ownership.manage" capability (same one
# transfer-ownership uses) rather than adding a new entry to the closed,
# approved app_has_permission() matrix in 0001_initial.sql.
_Owner = Depends(require_permission("ownership.manage"))


@router.post("/campaigns/{campaign_id}/purge", response_model=ErasureOut)
def purge_campaign(
    campaign_id: UUID,
    payload: ErasureConfirmIn,
    context: WorkspaceContext = _Admin,
    db: Session = Depends(get_db),
) -> ErasureOut:
    return ErasureService(db).purge_campaign(context, campaign_id, payload.confirm)


@router.post("/campaigns/{campaign_id}/erase", response_model=ErasureOut)
def erase_campaign(
    campaign_id: UUID,
    payload: ErasureConfirmIn,
    context: WorkspaceContext = _Admin,
    db: Session = Depends(get_db),
) -> ErasureOut:
    return ErasureService(db).erase_campaign(context, campaign_id, payload.confirm)


@router.post("/leads/{lead_id}/erase", response_model=ErasureOut)
def erase_lead(
    lead_id: UUID,
    payload: ErasureConfirmIn,
    context: WorkspaceContext = _Admin,
    db: Session = Depends(get_db),
) -> ErasureOut:
    return ErasureService(db).erase_lead(context, lead_id, payload.confirm)


@router.post("/leads/bulk-erase", response_model=BulkActionOut)
def bulk_erase_leads(
    payload: ErasureBulkIn,
    context: WorkspaceContext = _Admin,
    db: Session = Depends(get_db),
) -> BulkActionOut:
    return ErasureService(db).bulk_erase_leads(context, payload.ids, payload.confirm)


@router.post("/leads/bulk-delete", response_model=LeadBulkDeleteOut)
def bulk_delete_leads(
    payload: LeadBulkDeleteIn,
    context: WorkspaceContext = _Admin,
    db: Session = Depends(get_db),
) -> LeadBulkDeleteOut:
    """Delete up to 1,000 leads (by id or by the Leads page filter) with the
    single-delete semantics (I-86); `dry_run` counts them for the confirm dialog."""
    return ErasureService(db).bulk_delete_leads(context, payload)


@router.post("/templates/{template_id}/purge", response_model=ErasureOut)
def purge_template(
    template_id: UUID,
    payload: ErasureConfirmIn,
    context: WorkspaceContext = _Admin,
    db: Session = Depends(get_db),
) -> ErasureOut:
    return ErasureService(db).purge_template(context, template_id, payload.confirm)


@router.post("/lead-lists/{list_id}/purge", response_model=ErasureOut)
def purge_lead_list(
    list_id: UUID,
    payload: ErasureConfirmIn,
    context: WorkspaceContext = _Admin,
    db: Session = Depends(get_db),
) -> ErasureOut:
    return ErasureService(db).purge_lead_list(context, list_id, payload.confirm)


@router.post("/lead-lists/bulk-purge", response_model=BulkActionOut)
def bulk_purge_lead_lists(
    payload: ErasureBulkIn,
    context: WorkspaceContext = _Admin,
    db: Session = Depends(get_db),
) -> BulkActionOut:
    return ErasureService(db).bulk_purge_lead_lists(
        context, payload.ids, payload.confirm
    )


@router.post("/imports/{import_id}/purge", response_model=ErasureOut)
def purge_import(
    import_id: UUID,
    payload: ErasureConfirmIn,
    context: WorkspaceContext = _Admin,
    db: Session = Depends(get_db),
) -> ErasureOut:
    return ErasureService(db).purge_import(context, import_id, payload.confirm)


@router.post("/mailboxes/{mailbox_id}/purge", response_model=ErasureOut)
def purge_mailbox(
    mailbox_id: UUID,
    payload: ErasureConfirmIn,
    context: WorkspaceContext = _Admin,
    db: Session = Depends(get_db),
) -> ErasureOut:
    return ErasureService(db).purge_mailbox(context, mailbox_id, payload.confirm)


@router.post("/purge", response_model=ErasureOut)
def purge_workspace(
    payload: ErasureConfirmIn,
    context: WorkspaceContext = _Owner,
    db: Session = Depends(get_db),
) -> ErasureOut:
    """Permanently deletes the workspace and everything in it. Irreversible."""
    return ErasureService(db).purge_workspace(context, payload.confirm)
