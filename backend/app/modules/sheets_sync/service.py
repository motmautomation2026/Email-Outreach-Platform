"""Campaign → Google Sheets sync: API service and worker runner (ADR-0024).

Neither side holds a database connection during Google calls: the API commits
before them and re-enters its scope after (ADR-0016 pattern); the worker claims a
lease, loads its data, commits, talks to Google, then finalizes in a new
transaction fenced on the lease and the config version.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import RowMapping, text
from sqlalchemy.orm import Session

from app.api.deps import WorkspaceContext
from app.core.config import Settings
from app.core.errors import AppError
from app.db.context import enter_api_scope
from app.db.read_together import read_together
from app.modules.notifications.service import NotificationService
from app.modules.sheets_sync.catalogue import (
    DEFAULT_CAMPAIGN_HEADER,
    DEFAULT_TEAM_HEADERS,
    FIELDS,
    column_letter,
    find_campaign_header,
    mapping_problems,
    parse_spreadsheet_id,
    quote_tab,
    suggest_mapping,
)
from app.modules.sheets_sync.differ import (
    Plan,
    build_layout,
    date_columns,
    diff,
    missing_headers,
    needed_columns,
)
from app.modules.sheets_sync.google_client import (
    HttpSheetsClient,
    ServiceAccount,
    SheetsClient,
    SheetsError,
    load_service_account,
)
from app.modules.sheets_sync.repository import SheetSyncRepository
from app.modules.sheets_sync.rows import LeadFacts
from app.modules.sheets_sync.schemas import (
    CatalogueFieldOut,
    HeaderSuggestionOut,
    SheetSyncConfigOut,
    SheetSyncOut,
    SheetSyncPreviewIn,
    SheetSyncPreviewOut,
    SheetSyncRunOut,
    SheetSyncSaveIn,
)
from app.modules.sheets_sync.writer import write_plan

logger = logging.getLogger(__name__)

SYNC_TASK = "sheets_sync.run"
SYNC_QUEUE = "maintenance"
ACTIVE_CAMPAIGN_STATUSES = ("RUNNING", "PAUSED", "COMPLETED")
LEASE_SECONDS = 600
RUN_RETENTION_DAYS = 90
MAX_BACKOFF_SECONDS = 3600
NOTIFICATION_TYPE = "campaign.sheet_sync_failed"

ClientFactory = Callable[[ServiceAccount], SheetsClient]


class NeedsMapping(SheetsError):
    """The tab no longer matches the saved mapping (D5): pause, never delete."""


def _default_client(account: ServiceAccount) -> SheetsClient:
    return HttpSheetsClient(account)


def _close(client: SheetsClient) -> None:
    close = getattr(client, "close", None)
    if close is not None:
        close()


def read_headers(client: SheetsClient, spreadsheet_id: str, tab_name: str) -> list[str]:
    titles = client.sheet_titles(spreadsheet_id)
    if tab_name not in titles:
        raise SheetsError(
            "tab_missing", f'The tab "{tab_name}" was not found in the spreadsheet.'
        )
    rows = client.get_ranges(
        spreadsheet_id, [f"{quote_tab(tab_name)}!1:1"], columns=False
    )
    return rows[0][0] if rows and rows[0] else []


def sync_tab(
    client: SheetsClient,
    *,
    spreadsheet_id: str,
    tab_name: str,
    mapping: dict[str, str | None],
    campaign_header: str,
    has_written: bool,
    campaign_id: UUID,
    campaign_name: str,
    tz: ZoneInfo,
    leads: list[LeadFacts],
) -> Plan:
    """The Google half of one run: read, diff, write.

    Raises SheetsError or NeedsMapping."""
    headers = read_headers(client, spreadsheet_id, tab_name)
    missing = missing_headers(headers, mapping)
    if missing:
        raise NeedsMapping(
            "mapped_header_missing",
            "These columns are no longer in the header row: "
            + ", ".join(missing)[:800],
        )
    layout = build_layout(headers, mapping, campaign_header)
    if not layout.campaign_col_exists and has_written:
        # Re-appending it would duplicate every row this campaign already wrote.
        raise NeedsMapping(
            "campaign_column_missing",
            f'The "{campaign_header}" column Outly uses to find its rows is missing.',
        )
    tab = quote_tab(tab_name)
    dates = date_columns(layout)
    columns: dict[int, list[str]] = {}
    for unformatted in (False, True):
        cols = [c for c in needed_columns(layout) if (c in dates) == unformatted]
        if not cols:
            continue
        data = client.get_ranges(
            spreadsheet_id,
            [f"{tab}!{column_letter(c)}2:{column_letter(c)}" for c in cols],
            columns=True,
            unformatted=unformatted,
        )
        columns |= {c: (vr[0] if vr else []) for c, vr in zip(cols, data, strict=False)}
    plan = diff(
        layout,
        columns,
        leads,
        campaign_id=campaign_id,
        campaign_name=campaign_name,
        tz=tz,
    )
    write_plan(client, spreadsheet_id, tab_name, layout, plan, campaign_header)
    return plan


def _sheets_app_error(exc: SheetsError) -> AppError:
    return AppError(exc.code, exc.message, status_code=503 if exc.transient else 422)


def _mapping(value: Any) -> dict[str, str | None]:
    return dict(json.loads(value) if isinstance(value, str) else value)


def _config_out(row: RowMapping, campaign_status: str) -> SheetSyncConfigOut:
    lease = row["lease_expires_at"]
    return SheetSyncConfigOut(
        id=row["id"],
        campaign_id=row["campaign_id"],
        spreadsheet_id=row["spreadsheet_id"],
        tab_name=row["tab_name"],
        column_mapping=_mapping(row["column_mapping"]),
        campaign_column_header=row["campaign_column_header"],
        # D4: archiving stops the sync; show it even before the worker records it.
        status="STOPPED" if campaign_status == "ARCHIVED" else row["status"],
        last_synced_at=row["last_synced_at"],
        next_sync_at=row["next_sync_at"],
        last_error_code=row["last_error_code"],
        last_error_message=row["last_error_message"],
        last_row_count=row["last_row_count"],
        syncing=lease is not None and lease > datetime.now(UTC),
        version=row["version"],
    )


class SheetSyncService:
    def __init__(
        self,
        session: Session,
        *,
        client_factory: ClientFactory = _default_client,
        producer: Any = None,
        settings: Settings | None = None,
    ) -> None:
        self.session = session
        self.repo = SheetSyncRepository(session)
        self.client_factory = client_factory
        self.producer = producer
        self.settings = settings or Settings.current()

    def _campaign(self, context: WorkspaceContext, campaign_id: UUID) -> RowMapping:
        campaign = self.repo.campaign(context.workspace_id, campaign_id)
        if campaign is None:
            raise AppError("not_found", "Campaign not found", status_code=404)
        return campaign

    def _require_active(self, campaign: RowMapping) -> None:
        if campaign["status"] not in ACTIVE_CAMPAIGN_STATUSES:
            raise AppError(
                "campaign_not_active",
                "Sheet sync needs a running, paused or completed campaign.",
                status_code=409,
            )

    def _account(self) -> ServiceAccount:
        account = load_service_account(self.settings)
        if account is None:
            raise AppError(
                "sheets_not_configured",
                "Google Sheets sync is not configured on this server.",
                status_code=503,
            )
        return account

    def _read_headers(
        self, context: WorkspaceContext, sheet_id: str, tab: str
    ) -> list[str]:
        """Read the header row with no database connection held."""
        client = self.client_factory(self._account())
        self.session.commit()
        try:
            return read_headers(client, sheet_id, tab)
        except SheetsError as exc:
            raise _sheets_app_error(exc) from exc
        finally:
            _close(client)
            enter_api_scope(
                self.session, user_id=context.user_id, workspace_id=context.workspace_id
            )

    @staticmethod
    def _sheet_id(value: str) -> str:
        sheet_id = parse_spreadsheet_id(value)
        if sheet_id is None:
            raise AppError(
                "invalid_spreadsheet",
                "Paste a Google Sheets link or spreadsheet ID.",
                status_code=422,
            )
        return sheet_id

    def get(self, context: WorkspaceContext, campaign_id: UUID) -> SheetSyncOut:
        campaign, row = read_together(
            self.session,
            lambda: self._campaign(context, campaign_id),
            lambda: self.repo.config(context.workspace_id, campaign_id),
        )
        account = load_service_account(self.settings)
        runs = self.repo.recent_runs(context.workspace_id, row["id"]) if row else []
        return SheetSyncOut(
            configured=account is not None,
            service_account_email=account.client_email if account else None,
            sync=_config_out(row, campaign["status"]) if row else None,
            recent_runs=[SheetSyncRunOut(**r) for r in runs],
            field_catalogue=[
                CatalogueFieldOut(id=f, header=h) for f, h in FIELDS.items()
            ],
            team_owned_defaults=list(DEFAULT_TEAM_HEADERS),
        )

    def preview(
        self, context: WorkspaceContext, campaign_id: UUID, payload: SheetSyncPreviewIn
    ) -> SheetSyncPreviewOut:
        self._campaign(context, campaign_id)
        sheet_id = self._sheet_id(payload.spreadsheet)
        headers = self._read_headers(context, sheet_id, payload.tab_name)
        suggested = suggest_mapping(headers)
        existing = find_campaign_header(headers)
        return SheetSyncPreviewOut(
            spreadsheet_id=sheet_id,
            tab_name=payload.tab_name,
            headers=[
                HeaderSuggestionOut(
                    header=h, column=column_letter(i), suggestion=suggested.get(h)
                )
                for i, h in enumerate(headers)
                if h.strip()
            ],
            suggested_mapping=suggested,
            unmapped=[h for h, v in suggested.items() if v is None],
            email_column_found="email" in suggested.values(),
            campaign_column_header=existing or DEFAULT_CAMPAIGN_HEADER,
            campaign_column_exists=existing is not None,
        )

    def save(
        self, context: WorkspaceContext, campaign_id: UUID, payload: SheetSyncSaveIn
    ) -> SheetSyncOut:
        self._require_active(self._campaign(context, campaign_id))
        sheet_id = self._sheet_id(payload.spreadsheet)
        problems = mapping_problems(payload.column_mapping)
        if problems:
            raise AppError(
                "invalid_mapping",
                "; ".join(problems),
                status_code=422,
                details=problems,
            )
        headers = self._read_headers(context, sheet_id, payload.tab_name)
        campaign_header = find_campaign_header(headers) or DEFAULT_CAMPAIGN_HEADER
        mapping = {
            h: v for h, v in payload.column_mapping.items() if h != campaign_header
        }
        missing = missing_headers(headers, mapping)
        if missing:
            raise AppError(
                "mapping_headers_missing",
                "These mapped columns are not in the header row: " + ", ".join(missing),
                status_code=422,
                details=missing,
            )
        # Time passed during the Google call: re-check under the new transaction.
        self._require_active(self._campaign(context, campaign_id))
        self.repo.save_config(
            workspace_id=context.workspace_id,
            campaign_id=campaign_id,
            user_id=context.user_id,
            spreadsheet_id=sheet_id,
            tab_name=payload.tab_name,
            mapping=mapping,
            campaign_header=campaign_header,
        )
        self._publish(context, campaign_id)
        return self.get(context, campaign_id)

    def sync_now(self, context: WorkspaceContext, campaign_id: UUID) -> SheetSyncOut:
        self._require_active(self._campaign(context, campaign_id))
        self._account()
        if self.repo.make_due_now(context.workspace_id, campaign_id) is None:
            row = self.repo.config(context.workspace_id, campaign_id)
            if row is None:
                raise AppError(
                    "not_found", "This campaign has no sheet sync", status_code=404
                )
            raise AppError(
                "sheet_sync_needs_mapping"
                if row["status"] == "NEEDS_MAPPING"
                else "sheet_sync_stopped",
                "Save the column mapping to restart the sync."
                if row["status"] == "NEEDS_MAPPING"
                else "The sync is stopped. Save it again to restart.",
                status_code=409,
            )
        self._publish(context, campaign_id)
        return self.get(context, campaign_id)

    def custom_fields(self, context: WorkspaceContext, campaign_id: UUID) -> list[str]:
        self._campaign(context, campaign_id)
        return self.repo.custom_field_keys(context.workspace_id, campaign_id)

    def stop(self, context: WorkspaceContext, campaign_id: UUID) -> SheetSyncOut:
        self._campaign(context, campaign_id)
        if self.repo.stop(context.workspace_id, campaign_id) is None:
            raise AppError(
                "not_found", "This campaign has no sheet sync", status_code=404
            )
        return self.get(context, campaign_id)

    def _publish(self, context: WorkspaceContext, campaign_id: UUID) -> None:
        """Commit the due config, then offer it to a worker at once. A lost publish
        is harmless: the scheduler's discovery picks the due config up."""
        row = self.repo.config(context.workspace_id, campaign_id)
        assert row is not None
        self.session.commit()
        try:
            producer = self.producer
            if producer is None:
                from app.services.task_dispatch import get_task_producer

                producer = get_task_producer(self.settings)
            producer.send_task(
                SYNC_TASK,
                kwargs={
                    "workspace_id": str(context.workspace_id),
                    "sync_id": str(row["id"]),
                },
                queue=SYNC_QUEUE,
            )
        except Exception:  # broker down: the DB state already guarantees pickup
            logger.warning(
                "sheet sync publish failed; scheduler will dispatch it", exc_info=True
            )
        enter_api_scope(
            self.session, user_id=context.user_id, workspace_id=context.workspace_id
        )


@dataclass(frozen=True)
class RunResult:
    status: str
    rows_added: int = 0
    rows_updated: int = 0
    error_code: str | None = None


class SheetSyncRunner:
    """One sync run for the worker task. Safe to repeat: the lease admits one run
    per config, and the diff only writes what still differs."""

    def __init__(
        self,
        session: Session,
        *,
        client_factory: ClientFactory = _default_client,
        settings: Settings | None = None,
    ) -> None:
        self.session = session
        self.repo = SheetSyncRepository(session)
        self.client_factory = client_factory
        self.settings = settings or Settings.current()

    def run(self, workspace_id: UUID, sync_id: UUID, owner: str) -> RunResult:
        repo = self.repo
        repo.enter_worker(workspace_id)
        cfg = repo.claim(workspace_id, sync_id, owner, LEASE_SECONDS)
        self.session.commit()
        if cfg is None:
            return RunResult("SKIPPED")
        started = datetime.now(UTC)

        repo.enter_worker(workspace_id)
        campaign = repo.campaign(workspace_id, cfg["campaign_id"])
        if (
            campaign is None or campaign["status"] == "ARCHIVED"
        ):  # D4: only archive stops it
            code = "campaign_archived"
            repo.finish(
                workspace_id=workspace_id,
                sync_id=sync_id,
                owner=owner,
                version=cfg["version"],
                status="STOPPED",
                next_sync_at=None,
                error_code=code,
                error_message="The campaign was archived, so the sync stopped.",
                failure_count=cfg["failure_count"],
                row_count=None,
                synced=False,
            )
            self.session.commit()
            return RunResult("STOPPED", error_code=code)
        leads = [
            LeadFacts(**dict(r))
            for r in repo.lead_facts(workspace_id, cfg["campaign_id"])
        ]
        self.session.commit()  # no connection held during Google I/O

        try:
            tz = ZoneInfo(campaign["timezone"])
        except (ZoneInfoNotFoundError, ValueError):
            tz = ZoneInfo("UTC")
        plan: Plan | None = None
        error: SheetsError | None = None
        account = load_service_account(self.settings)
        try:
            if account is None:
                raise SheetsError(
                    "sheets_not_configured",
                    "Google Sheets sync is not configured on this server.",
                )
            client = self.client_factory(account)
            try:
                plan = sync_tab(
                    client,
                    spreadsheet_id=cfg["spreadsheet_id"],
                    tab_name=cfg["tab_name"],
                    mapping=_mapping(cfg["column_mapping"]),
                    campaign_header=cfg["campaign_column_header"],
                    has_written=cfg["last_row_count"] > 0,
                    campaign_id=cfg["campaign_id"],
                    campaign_name=campaign["name"],
                    tz=tz,
                    leads=leads,
                )
            finally:
                _close(client)
        except SheetsError as exc:
            error = exc

        repo.enter_worker(workspace_id)
        now = datetime.now(UTC)
        if error is None:
            assert plan is not None
            result = RunResult("ACTIVE", len(plan.appends), len(plan.updates))
            repo.finish(
                workspace_id=workspace_id,
                sync_id=sync_id,
                owner=owner,
                version=cfg["version"],
                status="ACTIVE",
                next_sync_at=now
                + timedelta(seconds=self.settings.sheets_sync_interval_seconds),
                error_code=None,
                error_message=None,
                failure_count=0,
                row_count=plan.matched + len(plan.appends),
                synced=True,
            )
        else:
            failures = cfg["failure_count"] + 1
            status = "NEEDS_MAPPING" if isinstance(error, NeedsMapping) else "ERROR"
            delay = min(60 * 2 ** (failures - 1), MAX_BACKOFF_SECONDS)
            result = RunResult(status, error_code=error.code)
            changed = repo.finish(
                workspace_id=workspace_id,
                sync_id=sync_id,
                owner=owner,
                version=cfg["version"],
                status=status,
                next_sync_at=now + timedelta(seconds=delay)
                if error.transient
                else None,
                error_code=error.code,
                error_message=error.message[:1000],
                failure_count=failures,
                row_count=None,
                synced=False,
            )
            new_incident = cfg["status"] not in ("ERROR", "NEEDS_MAPPING") or (
                cfg["last_error_code"] != error.code
            )
            if changed and new_incident:
                self._notify(workspace_id, cfg, campaign["name"], error, failures)
        repo.record_run(
            workspace_id=workspace_id,
            sync_id=sync_id,
            started_at=started,
            rows_added=result.rows_added,
            rows_updated=result.rows_updated,
            error_code=result.error_code,
            error_message=error.message[:1000] if error else None,
            retention_days=RUN_RETENTION_DAYS,
        )
        self.session.commit()
        logger.info(
            "sheet sync %s: status=%s added=%d updated=%d code=%s",
            sync_id,
            result.status,
            result.rows_added,
            result.rows_updated,
            result.error_code,
        )
        return result

    def _notify(
        self,
        workspace_id: UUID,
        cfg: RowMapping,
        campaign_name: str,
        error: SheetsError,
        failures: int,
    ) -> None:
        """One notification per incident to MANAGER+ (the I-80 pattern: the domain
        event is the source and its semantic key makes a repeat a no-op)."""
        now = datetime.now(UTC)
        event_id = self.session.execute(
            text(
                """
                INSERT INTO public.domain_events (
                    id, workspace_id, event_type, aggregate_type, aggregate_id,
                    semantic_key, occurred_at, recorded_at, payload
                ) VALUES (
                    :id, :ws, 'campaign.sheet_sync_failed', 'campaign_sheet_sync', :sid,
                    :key, :now, :now, CAST(:payload AS jsonb)
                )
                ON CONFLICT (workspace_id, event_type, semantic_key) DO NOTHING
                RETURNING id
                """
            ),
            {
                "id": str(uuid4()),
                "ws": str(workspace_id),
                "sid": str(cfg["id"]),
                "key": f"{cfg['id']}:{cfg['version']}:{error.code}:{failures}",
                "now": now,
                "payload": json.dumps(
                    {"campaign_id": str(cfg["campaign_id"]), "code": error.code}
                ),
            },
        ).scalar()
        if event_id is None:
            return
        managers = self.session.execute(
            text(
                """
                SELECT user_id FROM public.workspace_memberships
                WHERE workspace_id = :ws AND status = 'ACTIVE'
                  AND role_code IN ('MANAGER', 'ADMIN', 'OWNER')
                """
            ),
            {"ws": str(workspace_id)},
        ).all()
        summary = (
            f'Google Sheets sync for "{campaign_name}" needs attention: {error.message}'
        )[:1000]
        notifications = NotificationService(self.session)
        for (user_id,) in managers:
            notifications.create_notification(
                workspace_id=workspace_id,
                recipient_user_id=UUID(str(user_id)),
                notification_type=NOTIFICATION_TYPE,
                source_event_id=UUID(str(event_id)),
                summary=summary,
                resource_link=f"/app/campaigns/{cfg['campaign_id']}/overview",
            )
