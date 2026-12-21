"""SQL for the sheet sync: the API (as app_api), the worker (as app_worker_general)
and the scheduler's discovery (as app_scheduler). PostgreSQL only; grants and RLS
are in migration 0053."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import CursorResult, RowMapping, text
from sqlalchemy.orm import Session

from app.db.context import enter_worker_scope

WORKER_ROLE = "app_worker_general"
_CONFIG_COLUMNS = """
    id, workspace_id, campaign_id, spreadsheet_id, tab_name, column_mapping,
    campaign_column_header, status, last_synced_at, next_sync_at, last_error_code,
    last_error_message, last_row_count, failure_count, lease_expires_at, version,
    created_by, created_at, updated_at
"""


class SheetSyncRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def _one(self, sql: str, params: dict[str, Any]) -> RowMapping | None:
        return self.session.execute(text(sql), params).mappings().first()

    # -- shared reads (RLS scopes them to the caller's workspace) ----------------

    def campaign(self, workspace_id: UUID, campaign_id: UUID) -> RowMapping | None:
        return self._one(
            """
            SELECT c.id, c.name, c.status, COALESCE(s.timezone, 'UTC') AS timezone
            FROM public.campaigns c
            LEFT JOIN public.campaign_settings_versions s
              ON s.workspace_id = c.workspace_id AND s.id = c.current_settings_id
            WHERE c.workspace_id = :ws AND c.id = :cid
            """,
            {"ws": str(workspace_id), "cid": str(campaign_id)},
        )

    def config(self, workspace_id: UUID, campaign_id: UUID) -> RowMapping | None:
        return self._one(
            f"SELECT {_CONFIG_COLUMNS} FROM public.campaign_sheet_syncs"
            " WHERE workspace_id = :ws AND campaign_id = :cid",
            {"ws": str(workspace_id), "cid": str(campaign_id)},
        )

    def recent_runs(
        self, workspace_id: UUID, sync_id: UUID, limit: int = 10
    ) -> list[RowMapping]:
        return list(
            self.session.execute(
                text(
                    """
                    SELECT started_at, finished_at, rows_added, rows_updated, error_code
                    FROM public.campaign_sheet_sync_runs
                    WHERE workspace_id = :ws AND sync_id = :sid
                    ORDER BY started_at DESC LIMIT :limit
                    """
                ),
                {"ws": str(workspace_id), "sid": str(sync_id), "limit": limit},
            ).mappings()
        )

    def custom_field_keys(
        self, workspace_id: UUID, campaign_id: UUID, limit: int = 200
    ) -> list[str]:
        """Distinct custom-field keys of the campaign's enrolled leads (erased excluded)."""
        rows = self.session.execute(
            text(
                """
                SELECT DISTINCT k.key
                FROM public.campaign_enrollments e
                JOIN public.leads l ON l.workspace_id = e.workspace_id AND l.id = e.lead_id
                CROSS JOIN LATERAL pg_catalog.jsonb_object_keys(l.custom_fields) AS k(key)
                WHERE e.workspace_id = :ws AND e.campaign_id = :cid AND l.erased_at IS NULL
                ORDER BY k.key
                LIMIT :limit
                """
            ),
            {"ws": str(workspace_id), "cid": str(campaign_id), "limit": limit},
        ).all()
        return [str(r[0]) for r in rows]

    # -- API writes ----------------------------------------------------------------

    def save_config(
        self,
        *,
        workspace_id: UUID,
        campaign_id: UUID,
        user_id: UUID,
        spreadsheet_id: str,
        tab_name: str,
        mapping: dict[str, str | None],
        campaign_header: str,
    ) -> RowMapping:
        """Create or replace the config and (re)start it: ACTIVE, due now, error
        cleared. Bumps version, which fences a run already in flight."""
        row = self._one(
            f"""
            INSERT INTO public.campaign_sheet_syncs AS s (
                id, workspace_id, campaign_id, spreadsheet_id, tab_name, column_mapping,
                campaign_column_header, status, next_sync_at, created_by
            ) VALUES (
                :id, :ws, :cid, :sheet, :tab, CAST(:mapping AS jsonb), :header, 'ACTIVE',
                pg_catalog.transaction_timestamp(), :uid
            )
            ON CONFLICT (workspace_id, campaign_id) DO UPDATE SET
                spreadsheet_id = EXCLUDED.spreadsheet_id,
                tab_name = EXCLUDED.tab_name,
                column_mapping = EXCLUDED.column_mapping,
                campaign_column_header = EXCLUDED.campaign_column_header,
                status = 'ACTIVE',
                next_sync_at = pg_catalog.transaction_timestamp(),
                last_error_code = NULL,
                last_error_message = NULL,
                failure_count = 0,
                version = s.version + 1,
                updated_at = pg_catalog.transaction_timestamp()
            RETURNING {_CONFIG_COLUMNS}
            """,
            {
                "id": str(uuid4()),
                "ws": str(workspace_id),
                "cid": str(campaign_id),
                "sheet": spreadsheet_id,
                "tab": tab_name,
                "mapping": json.dumps(mapping),
                "header": campaign_header,
                "uid": str(user_id),
            },
        )
        assert row is not None
        return row

    def stop(self, workspace_id: UUID, campaign_id: UUID) -> RowMapping | None:
        return self._one(
            f"""
            UPDATE public.campaign_sheet_syncs
            SET status = 'STOPPED', next_sync_at = NULL, version = version + 1,
                updated_at = pg_catalog.transaction_timestamp()
            WHERE workspace_id = :ws AND campaign_id = :cid
            RETURNING {_CONFIG_COLUMNS}
            """,
            {"ws": str(workspace_id), "cid": str(campaign_id)},
        )

    def make_due_now(self, workspace_id: UUID, campaign_id: UUID) -> RowMapping | None:
        """Sync now: ACTIVE or ERROR configs become due immediately."""
        return self._one(
            f"""
            UPDATE public.campaign_sheet_syncs
            SET next_sync_at = pg_catalog.transaction_timestamp(),
                updated_at = pg_catalog.transaction_timestamp()
            WHERE workspace_id = :ws AND campaign_id = :cid AND status IN ('ACTIVE', 'ERROR')
            RETURNING {_CONFIG_COLUMNS}
            """,
            {"ws": str(workspace_id), "cid": str(campaign_id)},
        )

    # -- scheduler (cross-tenant, read-only) -------------------------------------------

    def find_due(self, limit: int) -> list[tuple[UUID, UUID]]:
        """(workspace_id, sync_id) of due configs nobody holds a lease on."""
        self.session.execute(text("RESET ROLE; SET LOCAL ROLE app_scheduler"))
        rows = self.session.execute(
            text(
                """
                SELECT workspace_id, id FROM public.campaign_sheet_syncs
                WHERE status IN ('ACTIVE', 'ERROR')
                  AND next_sync_at <= pg_catalog.transaction_timestamp()
                  AND (lease_expires_at IS NULL
                       OR lease_expires_at < pg_catalog.transaction_timestamp())
                ORDER BY next_sync_at
                LIMIT :limit
                """
            ),
            {"limit": limit},
        ).all()
        return [(UUID(str(ws)), UUID(str(sid))) for ws, sid in rows]

    # -- worker -------------------------------------------------------------------------

    def enter_worker(self, workspace_id: UUID) -> None:
        enter_worker_scope(
            self.session, workspace_id=workspace_id, role_name=WORKER_ROLE
        )

    def claim(
        self, workspace_id: UUID, sync_id: UUID, owner: str, lease_seconds: int
    ) -> RowMapping | None:
        """None when nothing is due, or while another campaign's run is writing the
        same tab: both would pick the same empty rows. It stays due, so the scheduler
        offers it again within a minute."""
        self.session.execute(
            text(  # Serializes the check below between claims for one spreadsheet.
                """
                SELECT pg_catalog.pg_advisory_xact_lock(
                    pg_catalog.hashtextextended('sheet_sync:' || spreadsheet_id, 0))
                FROM public.campaign_sheet_syncs
                WHERE workspace_id = :ws AND id = :sid
                """
            ),
            {"ws": str(workspace_id), "sid": str(sync_id)},
        )
        return self._one(
            f"""
            UPDATE public.campaign_sheet_syncs AS s
            SET lease_owner = :owner,
                lease_expires_at = pg_catalog.transaction_timestamp()
                                   + pg_catalog.make_interval(secs => :ttl)
            WHERE workspace_id = :ws AND id = :sid
              AND status IN ('ACTIVE', 'ERROR')
              AND next_sync_at <= pg_catalog.transaction_timestamp()
              AND (lease_expires_at IS NULL
                   OR lease_expires_at < pg_catalog.transaction_timestamp())
              AND NOT EXISTS (
                  SELECT 1 FROM public.campaign_sheet_syncs other
                  WHERE other.workspace_id = s.workspace_id AND other.id <> s.id
                    AND other.spreadsheet_id = s.spreadsheet_id
                    AND other.tab_name = s.tab_name
                    AND other.lease_expires_at >= pg_catalog.transaction_timestamp())
            RETURNING {_CONFIG_COLUMNS}
            """,
            {
                "ws": str(workspace_id),
                "sid": str(sync_id),
                "owner": owner,
                "ttl": lease_seconds,
            },
        )

    def lead_facts(self, workspace_id: UUID, campaign_id: UUID) -> list[RowMapping]:
        """One row per enrollment whose earliest campaign email was SENT (D6), with the
        facts the row builder needs. Erased leads are excluded. Every aggregate is
        campaign-scoped so it rides messages_workspace_campaign_idx."""
        return list(
            self.session.execute(
                text(
                    """
                    WITH sent AS (
                        SELECT m.id, m.enrollment_id, m.accepted_at, m.content_subject
                        FROM public.messages m
                        WHERE m.workspace_id = :ws AND m.campaign_id = :cid
                          AND m.purpose = 'CAMPAIGN' AND m.status = 'SENT'
                          AND m.accepted_at IS NOT NULL
                    ), firsts AS (
                        SELECT DISTINCT ON (enrollment_id) enrollment_id, accepted_at, content_subject
                        FROM sent ORDER BY enrollment_id, accepted_at, id
                    ), ev AS (
                        SELECT s.enrollment_id,
                               max(s.accepted_at) AS last_sent,
                               bool_or(o.id IS NOT NULL) AS opened,
                               max(o.qualified_at) AS last_open,
                               bool_or(b.id IS NOT NULL) AS bounced,
                               max(b.first_occurred_at) AS last_bounce
                        FROM sent s
                        LEFT JOIN public.message_events o
                          ON o.workspace_id = :ws AND o.message_id = s.id
                         AND o.kind = 'OPENED' AND o.qualified_at IS NOT NULL
                        LEFT JOIN public.message_events b
                          ON b.workspace_id = :ws AND b.message_id = s.id AND b.kind = 'BOUNCED'
                        GROUP BY s.enrollment_id
                    ), outcomes AS (
                        SELECT ro.enrollment_id,
                               bool_or(ro.kind = 'UNSUBSCRIBED') AS unsubscribed,
                               bool_or(ro.kind = 'HARD_BOUNCE') AS hard_bounce,
                               max(ro.occurred_at) AS last_outcome
                        FROM public.recipient_outcomes ro
                        JOIN public.campaign_enrollments ce
                          ON ce.workspace_id = ro.workspace_id AND ce.id = ro.enrollment_id
                        WHERE ro.workspace_id = :ws AND ce.campaign_id = :cid
                          AND ro.kind IN ('UNSUBSCRIBED', 'HARD_BOUNCE')
                        GROUP BY ro.enrollment_id
                    ), replies AS (
                        SELECT DISTINCT ON (lk.enrollment_id)
                               lk.enrollment_id, im.received_at,
                               pg_catalog.substr(im.content_text, 1, 300) AS excerpt
                        FROM public.inbound_outreach_links lk
                        JOIN public.inbound_messages im
                          ON im.workspace_id = lk.workspace_id AND im.id = lk.inbound_message_id
                        WHERE lk.workspace_id = :ws AND lk.campaign_id = :cid
                          AND lk.status = 'CONFIRMED'
                          -- Human replies only: out-of-office/automated/bounce never count (ADR-0024).
                          AND COALESCE(im.classification, 'HUMAN_REPLY') = 'HUMAN_REPLY'
                        ORDER BY lk.enrollment_id, im.received_at DESC, im.id DESC
                    )
                    SELECT COALESCE(e.frozen_destination, l.original_address) AS email,
                           l.first_name, l.last_name, l.title, l.company, l.linkedin_url,
                           l.country, l.state, l.city, l.company_industry, l.company_website,
                           l.company_linkedin_url, l.custom_fields,
                           f.accepted_at AS first_sent_at, f.content_subject AS subject,
                           COALESCE(ev.opened, false) AS opened,
                           COALESCE(ev.bounced, false) OR COALESCE(o.hard_bounce, false) AS bounced,
                           COALESCE(o.unsubscribed, false) AS unsubscribed,
                           r.enrollment_id IS NOT NULL AS replied,
                           r.excerpt AS reply_excerpt,
                           GREATEST(ev.last_sent, ev.last_open, ev.last_bounce,
                                    o.last_outcome, r.received_at) AS last_activity_at
                    FROM firsts f
                    JOIN public.campaign_enrollments e
                      ON e.workspace_id = :ws AND e.id = f.enrollment_id
                    JOIN public.leads l ON l.workspace_id = e.workspace_id AND l.id = e.lead_id
                    LEFT JOIN ev ON ev.enrollment_id = f.enrollment_id
                    LEFT JOIN outcomes o ON o.enrollment_id = f.enrollment_id
                    LEFT JOIN replies r ON r.enrollment_id = f.enrollment_id
                    WHERE l.erased_at IS NULL
                    ORDER BY f.accepted_at, e.id
                    """
                ),
                {"ws": str(workspace_id), "cid": str(campaign_id)},
            ).mappings()
        )

    def finish(
        self,
        *,
        workspace_id: UUID,
        sync_id: UUID,
        owner: str,
        version: int,
        status: str,
        next_sync_at: datetime | None,
        error_code: str | None,
        error_message: str | None,
        failure_count: int,
        row_count: int | None,
        synced: bool,
    ) -> bool:
        """Record a run's outcome and release the lease, only if this run still holds
        the lease and the user has not changed the config since the claim."""
        result: CursorResult[Any] = self.session.execute(  # type: ignore[assignment]
            text(
                """
                UPDATE public.campaign_sheet_syncs
                SET status = :status, next_sync_at = :next, last_error_code = :code,
                    last_error_message = :msg, failure_count = :failures,
                    last_row_count = COALESCE(:rows, last_row_count),
                    last_synced_at = CASE WHEN :synced
                        THEN pg_catalog.transaction_timestamp() ELSE last_synced_at END,
                    lease_owner = NULL, lease_expires_at = NULL,
                    updated_at = pg_catalog.transaction_timestamp()
                WHERE workspace_id = :ws AND id = :sid AND lease_owner = :owner
                  AND version = :version
                """
            ),
            {
                "ws": str(workspace_id),
                "sid": str(sync_id),
                "owner": owner,
                "version": version,
                "status": status,
                "next": next_sync_at,
                "code": error_code,
                "msg": error_message,
                "failures": failure_count,
                "rows": row_count,
                "synced": synced,
            },
        )
        if result.rowcount:
            return True
        self.session.execute(
            text(
                """
                UPDATE public.campaign_sheet_syncs
                SET lease_owner = NULL, lease_expires_at = NULL
                WHERE workspace_id = :ws AND id = :sid AND lease_owner = :owner
                """
            ),
            {"ws": str(workspace_id), "sid": str(sync_id), "owner": owner},
        )
        return False

    def record_run(
        self,
        *,
        workspace_id: UUID,
        sync_id: UUID,
        started_at: datetime,
        rows_added: int,
        rows_updated: int,
        error_code: str | None,
        error_message: str | None,
        retention_days: int,
    ) -> None:
        params = {"ws": str(workspace_id), "sid": str(sync_id)}
        self.session.execute(
            text(
                """
                INSERT INTO public.campaign_sheet_sync_runs (
                    workspace_id, sync_id, started_at, finished_at, rows_added,
                    rows_updated, error_code, error_message
                ) VALUES (
                    :ws, :sid, :started, GREATEST(:started, pg_catalog.clock_timestamp()),
                    :added, :updated, :code, :msg
                )
                """
            ),
            {
                **params,
                "started": started_at,
                "added": rows_added,
                "updated": rows_updated,
                "code": error_code,
                "msg": error_message,
            },
        )
        self.session.execute(
            text(
                """
                DELETE FROM public.campaign_sheet_sync_runs
                WHERE workspace_id = :ws AND sync_id = :sid
                  AND started_at < pg_catalog.transaction_timestamp()
                                   - pg_catalog.make_interval(days => :days)
                """
            ),
            {**params, "days": retention_days},
        )
