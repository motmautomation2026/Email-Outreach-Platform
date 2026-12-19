from __future__ import annotations

import logging
from typing import Any
from uuid import UUID

from app.core.config import Settings
from app.db.session import session_scope
from app.modules.sheets_sync.service import SYNC_QUEUE, SYNC_TASK, SheetSyncRunner

from workers.celery_app import celery_app

logger = logging.getLogger(__name__)


# The maintenance queue (worker-general): low-volume, I/O-bound work that must not
# delay campaign planning/progression (campaigns) or reply sync (mailbox.sync).
@celery_app.task(name=SYNC_TASK, queue=SYNC_QUEUE, bind=True, acks_late=True)
def run_sheet_sync(self: Any, workspace_id: str, sync_id: str) -> dict[str, Any]:
    """One Google Sheets sync run (ADR-0024). Duplicates are harmless: the run
    claims a lease and returns SKIPPED when another holds it or nothing is due."""
    owner = f"sheets-{self.request.id or 'local'}"
    with session_scope(Settings.current()) as session:
        result = SheetSyncRunner(session).run(UUID(workspace_id), UUID(sync_id), owner)
    return {
        "status": result.status,
        "sync_id": sync_id,
        "rows_added": result.rows_added,
        "rows_updated": result.rows_updated,
        "error_code": result.error_code,
    }
