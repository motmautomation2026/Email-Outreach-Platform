from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.api.deps import WorkspaceContext
from app.core.config import Settings
from app.core.errors import AppError
from app.core.permissions import has_permission
from app.db.context import enter_api_scope
from app.modules.campaigns.attachment_service import default_storage_client
from app.modules.campaigns.repository import CampaignRepository
from app.modules.imports.storage import StorageError, SupabaseStorageClient
from app.modules.leads.repository import LeadRepository
from app.schemas.bulk import BulkActionOut, BulkItemResult
from app.schemas.erasure import (
    MAX_BULK_DELETE_IDS,
    ErasureOut,
    LeadBulkDeleteIn,
    LeadBulkDeleteOut,
)

logger = logging.getLogger(__name__)

StorageFactory = Callable[[], SupabaseStorageClient]

#: Imports have no human name, so the confirmation is this fixed word.
IMPORT_CONFIRMATION = "DELETE"
#: Same idea for a bulk request: there is no single name to type.
BULK_CONFIRMATION = "DELETE"
#: Most leads one bulk delete may match through a filter (I-86).
MAX_BULK_DELETE = MAX_BULK_DELETE_IDS
#: Above this many leads the confirmation is the count itself, not the word.
TYPE_COUNT_ABOVE = 50
#: Leads erased per transaction, so locks on their enrollments and messages are
#: held briefly instead of for the whole request (I-86 review F2).
DELETE_BATCH = 100
#: Refusal code of app_erase_lead -> the reason a bulk delete reports per lead.
_SKIP_REASON = {"in_flight": "send_in_flight", "not_found": "not_found"}

# Message prefix the SQL commands (migration 0033) raise for expected refusals.
_SQL_PREFIX = "erasure:"

_STATUS_FOR_CODE: dict[str, tuple[str, int]] = {
    "forbidden": ("forbidden", 403),
    "not_found": ("not_found", 404),
    "state": ("state_conflict", 409),
    "in_use": ("in_use", 409),
    "in_flight": ("in_flight", 409),
    "recent_sends": ("recent_sends", 409),
    "invalid": ("confirmation_mismatch", 422),
}


#: Database failures that are not one of the command's own refusals but that a user
#: can understand and act on: (code, HTTP status, message). Nothing internal is shown.
_NOT_AVAILABLE = (
    "not_available",
    503,
    "This action isn't available on this server yet because a database update "
    "for it hasn't been applied. Nothing was deleted. Ask an administrator to "
    "apply the latest database update.",
)
_BUSY = (
    "busy",
    409,
    "This took too long or clashed with other activity, so nothing was deleted. "
    "Please try again in a moment.",
)
_PERMISSION = (
    "database_permission",
    500,
    "The database refused this action, so nothing was deleted. "
    "Please contact support.",
)
_STATUS_FOR_SQLSTATE: dict[str, tuple[str, int, str]] = {
    "42883": _NOT_AVAILABLE,  # undefined_function
    "42P01": _NOT_AVAILABLE,  # undefined_table
    "42703": _NOT_AVAILABLE,  # undefined_column
    "42501": _PERMISSION,  # insufficient_privilege
    "57014": _BUSY,  # query_canceled (statement timeout)
    "55P03": _BUSY,  # lock_not_available
    "40P01": _BUSY,  # deadlock_detected
    "40001": _BUSY,  # serialization_failure
}


def _translate(exc: DBAPIError) -> AppError | None:
    """Turn a command failure into a client-safe error; None for anything else."""
    orig = getattr(exc, "orig", None)
    diag = getattr(orig, "diag", None)
    primary = getattr(diag, "message_primary", None) or ""
    if not primary.startswith(_SQL_PREFIX):
        sqlstate = getattr(orig, "sqlstate", None) or getattr(diag, "sqlstate", None)
        known = _STATUS_FOR_SQLSTATE.get(sqlstate or "")
        if known is None:
            return None
        # Server log only (never sent to the client): the database's own words
        # and the object involved, so an operator can find the real cause.
        logger.warning(
            "erasure command failed: sqlstate=%s message=%r table=%s constraint=%s",
            sqlstate,
            primary[:300],
            getattr(diag, "table_name", None),
            getattr(diag, "constraint_name", None),
        )
        code, status, message = known
        return AppError(code, message, status_code=status)
    code, status = _STATUS_FOR_CODE.get(
        primary[len(_SQL_PREFIX) :], ("erasure_refused", 409)
    )
    detail = getattr(diag, "message_detail", None)
    message = detail or {
        "forbidden": "You do not have permission to do this",
        "not_found": "Not found",
    }.get(code, "This cannot be done right now")
    return AppError(code, message, status_code=status)


class ErasureService:
    """Runs the purge / erase / delete commands (ADR-0015) and the file cleanup.

    The rules themselves (who may, what blocks it, what is removed or redacted) are
    in the database commands so a worker or script cannot bypass them; this class
    adds the typed confirmation, translates refusals, and removes stored files only
    after the database change has committed.
    """

    def __init__(
        self,
        session: Session,
        *,
        imports_storage: StorageFactory | None = None,
        attachments_storage: StorageFactory | None = None,
    ) -> None:
        self.session = session
        self._imports_storage = imports_storage or (
            lambda: SupabaseStorageClient(Settings.current())
        )
        self._attachments_storage = attachments_storage or default_storage_client

    # -- public commands ---------------------------------------------------

    def purge_campaign(
        self, context: WorkspaceContext, campaign_id: UUID, confirm: str
    ) -> ErasureOut:
        self._confirm(context, "campaigns", "name", campaign_id, confirm, "Campaign")
        result = self._run("app_delete_campaign", context, campaign_id)
        # Attachment files can be shared with a duplicated campaign: only the
        # ones nothing else references are removed.
        repo = CampaignRepository(self.session)
        orphaned = [
            key
            for key in result.get("storage_keys", [])
            if repo.count_storage_key_references(
                workspace_id=context.workspace_id, storage_key=key
            )
            == 0
        ]
        return self._finish(
            "campaign.delete",
            campaign_id,
            result.get("deleted", {}),
            [(self._attachments_storage, orphaned)],
        )

    def erase_campaign(
        self, context: WorkspaceContext, campaign_id: UUID, confirm: str
    ) -> ErasureOut:
        self._confirm(context, "campaigns", "name", campaign_id, confirm, "Campaign")
        result = self._run("app_erase_campaign", context, campaign_id)
        return self._finish("campaign.erase", campaign_id, result.get("redacted", {}))

    def erase_lead(
        self, context: WorkspaceContext, lead_id: UUID, confirm: str
    ) -> ErasureOut:
        self._confirm(
            context, "leads", "original_address", lead_id, confirm, "Lead"
        )
        result = self._run("app_erase_lead", context, lead_id)
        return self._finish("lead.erase", lead_id, result.get("redacted", {}))

    def purge_template(
        self, context: WorkspaceContext, template_id: UUID, confirm: str
    ) -> ErasureOut:
        self._confirm(context, "templates", "name", template_id, confirm, "Template")
        result = self._run("app_purge_template", context, template_id)
        return self._finish("template.purge", template_id, result.get("deleted", {}))

    def purge_lead_list(
        self, context: WorkspaceContext, list_id: UUID, confirm: str
    ) -> ErasureOut:
        self._confirm(context, "lead_lists", "name", list_id, confirm, "Lead list")
        result = self._run("app_purge_lead_list", context, list_id)
        return self._finish("lead_list.purge", list_id, result.get("deleted", {}))

    def bulk_purge_lead_lists(
        self, context: WorkspaceContext, list_ids: list[UUID], confirm: str
    ) -> BulkActionOut:
        """Delete several archived lists. Each runs the same database command as
        the single purge, so its refusals (not archived, used by a campaign) apply
        per item and one refusal doesn't stop the others."""
        return self._bulk(
            context,
            list_ids,
            confirm,
            operation="lead_list.purge",
            command="app_purge_lead_list",
            table="lead_lists",
            label="list",
        )

    def bulk_erase_leads(
        self, context: WorkspaceContext, lead_ids: list[UUID], confirm: str
    ) -> BulkActionOut:
        """Erase several ARCHIVED leads. A single erase doesn't require archiving,
        but a one-word confirmation over many people does, so nobody is erased in
        bulk without first having been taken out of use."""
        return self._bulk(
            context,
            lead_ids,
            confirm,
            operation="lead.erase",
            command="app_erase_lead",
            table="leads",
            label="lead",
        )

    def bulk_delete_leads(
        self, context: WorkspaceContext, payload: LeadBulkDeleteIn
    ) -> LeadBulkDeleteOut:
        """Delete many leads with the single-delete command (I-86, ADR-0026 §5): no
        archive step, each lead in its own savepoint so one refusal undoes only that
        lead, committed in batches of DELETE_BATCH. A real run must confirm the count
        (expected_count) and, above TYPE_COUNT_ABOVE, type it. An id outside the
        workspace is `not_found`; an already deleted lead is `already_deleted`, so a
        repeat call changes nothing. A dry run only counts."""
        if not has_permission(context.role_code, "workspace.manage"):
            raise AppError(
                "forbidden", "Only an admin or owner can delete leads", status_code=403
            )
        if payload.filter is not None:
            status = payload.filter.status
            rows = LeadRepository(self.session).list_leads(
                workspace_id=context.workspace_id,
                limit=MAX_BULK_DELETE + 1,
                after_id=None,
                status=None if status == "ALL" else status,
                query=(payload.filter.q or "").strip() or None,
                list_id=payload.filter.list_id,
            )
            if len(rows) > MAX_BULK_DELETE:
                raise AppError(
                    "validation_error",
                    f"More than {MAX_BULK_DELETE} leads match. Narrow the filter "
                    "and delete in parts.",
                    status_code=422,
                )
            ids = [UUID(str(row["id"])) for row in rows]
        else:
            ids = list(payload.ids or [])

        if not payload.dry_run:
            # Checked in the same transaction as the first batch; the ids are fixed
            # from here on, so later batches can't pick up newly matching leads.
            if payload.expected_count != len(ids):
                raise AppError(
                    "count_changed",
                    "The number of matching leads changed, review again",
                    status_code=409,
                )
            required = (
                str(len(ids)) if len(ids) > TYPE_COUNT_ABOVE else BULK_CONFIRMATION
            )
            if (payload.confirm or "").strip() != required:
                raise self._mismatch()

        found = {
            UUID(str(lead_id)): erased_at is not None
            for lead_id, erased_at in self.session.execute(
                text(
                    "SELECT id, erased_at FROM leads "
                    "WHERE workspace_id = :ws AND id = ANY(:ids)"
                ),
                {"ws": str(context.workspace_id), "ids": [str(i) for i in ids]},
            ).all()
        }
        live = [i for i in ids if i in found and not found[i]]
        in_active = self.session.execute(
            text(
                """
                SELECT count(DISTINCT e.lead_id) FROM campaign_enrollments e
                JOIN campaigns c ON c.workspace_id = e.workspace_id
                                AND c.id = e.campaign_id
                WHERE e.workspace_id = :ws AND e.lead_id = ANY(:ids)
                  AND e.state = 'ACTIVE'
                  AND c.status IN ('RUNNING', 'PAUSED', 'SCHEDULED')
                """
            ),
            {"ws": str(context.workspace_id), "ids": [str(i) for i in live]},
        ).scalar()

        reasons: dict[str, int] = {}

        def skip(reason: str) -> None:
            reasons[reason] = reasons.get(reason, 0) + 1

        deleted = 0
        attempted = 0
        for lead_id in ids:
            if lead_id not in found:
                skip("not_found")
            elif found[lead_id]:
                skip("already_deleted")
            elif not payload.dry_run:
                if attempted and attempted % DELETE_BATCH == 0:
                    # Commit the batch; the next one runs in a new transaction, so
                    # the role and context are set again. app_erase_lead re-checks
                    # the caller's permission for every lead.
                    self.session.commit()
                    enter_api_scope(
                        self.session,
                        user_id=context.user_id,
                        workspace_id=context.workspace_id,
                    )
                attempted += 1
                try:
                    self._run("app_erase_lead", context, lead_id)
                    deleted += 1
                except AppError as exc:
                    skip(_SKIP_REASON.get(exc.code, exc.code))
        if not payload.dry_run:
            # Counts only: never names or addresses.
            logger.info(
                "LEADS_BULK_DELETED workspace=%s matched=%d deleted=%d skipped=%s",
                context.workspace_id,
                len(ids),
                deleted,
                reasons,
            )
        return LeadBulkDeleteOut(
            dry_run=payload.dry_run,
            matched=len(ids),
            in_active_campaigns=int(in_active or 0),
            deleted=deleted,
            skipped=sum(reasons.values()),
            skipped_reasons=reasons,
        )

    def purge_import(
        self, context: WorkspaceContext, import_id: UUID, confirm: str
    ) -> ErasureOut:
        exists = self.session.execute(
            text(
                "SELECT 1 FROM import_jobs WHERE workspace_id = :ws AND id = :id"
            ),
            {"ws": str(context.workspace_id), "id": str(import_id)},
        ).first()
        if exists is None:
            raise AppError("not_found", "Import not found", status_code=404)
        if confirm.strip() != IMPORT_CONFIRMATION:
            raise self._mismatch()
        result = self._run("app_purge_import", context, import_id)
        return self._finish(
            "import.purge",
            import_id,
            result.get("deleted", {}),
            [(self._imports_storage, result.get("storage_keys", []))],
        )

    def purge_mailbox(
        self, context: WorkspaceContext, mailbox_id: UUID, confirm: str
    ) -> ErasureOut:
        self._confirm(
            context, "mailboxes", "original_address", mailbox_id, confirm, "Mailbox"
        )
        result = self._run("app_delete_mailbox", context, mailbox_id)
        return self._finish("mailbox.delete", mailbox_id, result.get("deleted", {}))

    def purge_workspace(self, context: WorkspaceContext, confirm: str) -> ErasureOut:
        """Permanently deletes the workspace and every row it owns. Irreversible.

        Doesn't reuse _confirm/_run: those assume a "workspace_id + id" row
        inside the workspace, but here the workspace itself is the target, so
        there is no workspace_id column to filter by.
        """
        row = self.session.execute(
            text("SELECT name FROM workspaces WHERE id = :id"),
            {"id": str(context.workspace_id)},
        ).first()
        if row is None:
            raise AppError("not_found", "Workspace not found", status_code=404)
        if confirm.strip() != str(row[0]).strip():
            raise self._mismatch()

        try:
            with self.session.begin_nested():
                value = self.session.execute(
                    text("SELECT public.app_delete_workspace(:ws, :confirm)"),
                    {"ws": str(context.workspace_id), "confirm": confirm},
                ).scalar_one()
        except DBAPIError as exc:
            translated = _translate(exc)
            if translated is None:
                raise
            raise translated from exc

        result = dict(value or {})
        return self._finish(
            "workspace.delete", context.workspace_id, result.get("deleted", {})
        )

    # -- internals ----------------------------------------------------------

    @staticmethod
    def _mismatch() -> AppError:
        return AppError(
            "confirmation_mismatch",
            "The confirmation text does not match",
            status_code=422,
        )

    def _confirm(
        self,
        context: WorkspaceContext,
        table: str,
        column: str,
        target_id: UUID,
        confirm: str,
        label: str,
    ) -> None:
        # table/column are fixed literals from this module, never request input.
        row = self.session.execute(
            text(
                f"SELECT {column} FROM {table} "  # noqa: S608
                "WHERE workspace_id = :ws AND id = :id"
            ),
            {"ws": str(context.workspace_id), "id": str(target_id)},
        ).first()
        if row is None:
            raise AppError("not_found", f"{label} not found", status_code=404)
        if confirm.strip() != str(row[0]).strip():
            raise self._mismatch()

    def _bulk(
        self,
        context: WorkspaceContext,
        ids: list[UUID],
        confirm: str,
        *,
        operation: str,
        command: str,
        table: str,
        label: str,
    ) -> BulkActionOut:
        if confirm.strip() != BULK_CONFIRMATION:
            raise self._mismatch()
        results: list[BulkItemResult] = []
        for target_id in ids:
            try:
                # table is a fixed literal from this module, never request input.
                row = self.session.execute(
                    text(
                        f"SELECT archived_at IS NOT NULL FROM {table} "  # noqa: S608
                        "WHERE workspace_id = :ws AND id = :id"
                    ),
                    {"ws": str(context.workspace_id), "id": str(target_id)},
                ).first()
                if row is None:
                    raise AppError(
                        "not_found", f"{label.capitalize()} not found", status_code=404
                    )
                if not row[0]:
                    raise AppError(
                        "state_conflict",
                        f"Archive the {label} before deleting it.",
                        status_code=409,
                    )
                # One transaction for the request (the role and workspace context
                # are transaction-local, so committing per item would drop them).
                # _run gives each item its own savepoint, so a refusal undoes only
                # that item; the request's commit keeps the rest.
                self._run(command, context, target_id)
                logger.info(
                    "erasure completed",
                    extra={"operation": operation, "target_id": str(target_id)},
                )
                results.append(BulkItemResult(id=target_id, ok=True))
            except AppError as exc:
                results.append(
                    BulkItemResult(
                        id=target_id, ok=False, code=exc.code, message=exc.message
                    )
                )
        succeeded = sum(1 for r in results if r.ok)
        return BulkActionOut(
            results=results, succeeded=succeeded, failed=len(results) - succeeded
        )

    def _run(
        self, function: str, context: WorkspaceContext, target_id: UUID
    ) -> dict[str, Any]:
        try:
            with self.session.begin_nested():
                value = self.session.execute(
                    text(f"SELECT public.{function}(:ws, :id)"),  # noqa: S608
                    {"ws": str(context.workspace_id), "id": str(target_id)},
                ).scalar_one()
        except DBAPIError as exc:
            translated = _translate(exc)
            if translated is None:
                raise
            raise translated from exc
        return dict(value or {})

    def _finish(
        self,
        operation: str,
        target_id: UUID,
        details: dict[str, Any],
        files: list[tuple[StorageFactory, list[str]]] | None = None,
    ) -> ErasureOut:
        # Commit first: a file must never be removed for a change that then
        # rolls back. From here on nothing else touches the database.
        self.session.commit()
        pending = 0
        for factory, keys in files or []:
            if not keys:
                continue
            client = factory()
            for key in keys:
                try:
                    client.delete_object(key)
                except StorageError:
                    pending += 1
                    logger.warning(
                        "erasure file cleanup failed", extra={"operation": operation}
                    )
        logger.info(
            "erasure completed",
            extra={"operation": operation, "target_id": str(target_id)},
        )
        return ErasureOut(
            operation=operation,
            target_id=target_id,
            details=details,
            files_pending_cleanup=pending,
        )
