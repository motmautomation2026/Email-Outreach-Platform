"""What the dashboard and the campaign analytics page read, as app_api. Every count
comes from `metrics`; only what is not a metric (names, holds, sync) is read here."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.db.read_together import read_together, scope_statement
from app.modules.analytics.metrics import (
    HIGH_BOUNCE_PERCENT,
    IS_HUMAN,
    MATCHED_REPLIES,
    Counts,
    Window,
    count_unread_replies,
    local_midnight,
    read_counts,
    sent_since,
    workspace_timezone,
)
from app.modules.analytics.schemas import (
    AttentionItem,
    AttentionKind,
    CampaignAnalytics,
    CampaignMailboxMetrics,
    CampaignStepMetrics,
    DashboardCampaign,
    DashboardMailbox,
    DashboardOut,
    LatestReply,
    MailboxStatus,
    PeriodOut,
)
from app.modules.campaigns.planning_failures import JOB_NEEDS_ATTENTION
from app.modules.campaigns.step_number import EMAIL_STEP_NUMBER
from app.modules.rate_limit.policy_service import (
    DAILY_WINDOW_SECONDS,
    MAILBOX_LIMIT_UNIT,
)
from app.modules.replies.repository import SYNC_STALE_AFTER

LATEST_REPLIES = 5

# The period, once the workspace's timezone is known.
WindowFor = Callable[[str], Window]


def _period(window: Window) -> PeriodOut:
    first, last = window.days or (None, None)
    return PeriodOut(start_date=first, end_date=last, timezone=window.timezone)


class AnalyticsRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def _rows(self, sql: str, **params: Any) -> Callable[[], list[dict[str, Any]]]:
        """A read, for read_together."""
        return lambda: [
            dict(r) for r in self.session.execute(text(sql), params).mappings()
        ]

    # -------------------------------------------------------------- dashboard

    def dashboard(
        self,
        workspace_id: UUID,
        window_for: WindowFor,
        *,
        now: datetime,
        opens_tracked: bool,
    ) -> DashboardOut:
        ws = str(workspace_id)

        def numbers() -> tuple[bool, Window, Counts, dict[UUID, int], dict[UUID, Any]]:
            # Without 0060 app_api may not read sync states at all, and a refused
            # statement would fail the whole page: ask first.
            [basics] = self._rows(
                """
                SELECT defaults->>'timezone' AS timezone,
                       pg_catalog.has_column_privilege(
                           'public.mailbox_sync_states', 'last_complete_at', 'SELECT'
                       ) AS sync_readable
                FROM public.workspaces WHERE id = :ws
                """,
                ws=ws,
            )()
            window = window_for(workspace_timezone(basics["timezone"]))
            today = now.astimezone(ZoneInfo(window.timezone)).date()
            counts, today_sent, syncs = read_together(
                self.session,
                lambda: read_counts(
                    self.session,
                    workspace_id,
                    window,
                    group_by=("campaign_id", "mailbox_id", "day"),
                ),
                lambda: sent_since(
                    self.session, workspace_id, local_midnight(today, window.timezone)
                ),
                self._rows(
                    """
                    SELECT mailbox_id, status, last_complete_at
                    FROM public.mailbox_sync_states
                    WHERE workspace_id = :ws AND sync_scope = 'INBOX'
                    """,
                    ws=ws,
                )
                if basics["sync_readable"]
                else list,
            )
            return (
                bool(basics["sync_readable"]),
                window,
                counts,
                today_sent,
                {s["mailbox_id"]: s for s in syncs},
            )

        (
            (sync_readable, window, counts, today_sent, syncs),
            mailbox_rows,
            holds,
            campaign_rows,
            reply_rows,
            unread,
        ) = read_together(
            self.session,
            numbers,
            self._rows(
                """
                SELECT mb.id, mb.original_address, mb.connection_state, mb.created_at,
                       (SELECT p.limit_value FROM public.tenant_rate_policies p
                        WHERE p.workspace_id = mb.workspace_id AND p.mailbox_id = mb.id
                          AND p.kind = 'MAILBOX' AND p.unit = :unit
                          AND p.window_seconds = :day AND p.window_kind = 'ROLLING'
                       ) AS daily_limit
                FROM public.mailboxes mb
                WHERE mb.workspace_id = :ws
                ORDER BY mb.original_address, mb.id
                """,
                ws=ws,
                unit=MAILBOX_LIMIT_UNIT,
                day=DAILY_WINDOW_SECONDS,
            ),
            self._rows(
                """
                SELECT DISTINCT target_kind, target_mailbox_id
                FROM public.safety_holds
                WHERE workspace_id = :ws AND status = 'ACTIVE'
                """,
                ws=ws,
            ),
            self._rows(
                f"""
                SELECT c.id, c.name, c.status, m.last_sent_at, r.last_reply_at,
                       COALESCE(m.unknown, 0) AS unknown,
                       EXISTS (SELECT 1 FROM public.campaign_planning_jobs j
                               WHERE j.workspace_id = c.workspace_id
                                 AND j.campaign_id = c.id
                                 AND {JOB_NEEDS_ATTENTION}) AS stuck
                FROM public.campaigns c
                LEFT JOIN (
                    SELECT campaign_id,
                           max(accepted_at) FILTER (WHERE status = 'SENT')
                               AS last_sent_at,
                           count(*) FILTER (WHERE status = 'UNKNOWN_OUTCOME') AS unknown
                    FROM public.messages
                    WHERE workspace_id = :ws AND purpose = 'CAMPAIGN'
                      AND status IN ('SENT', 'UNKNOWN_OUTCOME')
                    GROUP BY campaign_id
                ) m ON m.campaign_id = c.id
                LEFT JOIN (
                    SELECT l.campaign_id, max(im.received_at) AS last_reply_at
                    FROM {MATCHED_REPLIES}
                    WHERE l.workspace_id = :ws
                    GROUP BY l.campaign_id
                ) r ON r.campaign_id = c.id
                WHERE c.workspace_id = :ws AND c.erased_at IS NULL
                ORDER BY c.name, c.id
                """,
                ws=ws,
            ),
            self._rows(
                f"""
                SELECT * FROM (
                    SELECT im.conversation_id, im.received_at, l.campaign_id,
                           c.name AS campaign_name, left(im.content_text, 160) AS snippet,
                           im.participants->'from'->>'name' AS sender_name,
                           COALESCE(im.participants->'from'->>'address',
                                    im.participants->'from'->>'email', '') AS sender_email,
                           row_number() OVER (PARTITION BY im.conversation_id
                                              ORDER BY im.received_at DESC, im.id) AS nth
                    FROM {MATCHED_REPLIES}
                    JOIN public.campaigns c
                      ON c.workspace_id = l.workspace_id AND c.id = l.campaign_id
                    WHERE l.workspace_id = :ws AND {IS_HUMAN}
                ) newest
                WHERE nth = 1
                ORDER BY received_at DESC, conversation_id
                LIMIT :latest
                """,
                ws=ws,
                latest=LATEST_REPLIES,
            ),
            lambda: count_unread_replies(self.session, workspace_id),
            scope=scope_statement("app_api", workspace_id),
        )

        workspace_held = any(h["target_kind"] == "WORKSPACE" for h in holds)
        held = {h["target_mailbox_id"] for h in holds}
        attention: list[AttentionItem] = []
        if workspace_held:
            attention.append(AttentionItem(kind=AttentionKind.WORKSPACE_ON_HOLD))
        mailboxes = []
        for mb in mailbox_rows:
            sync = syncs.get(mb["id"])
            status = _mailbox_status(mb, on_hold=workspace_held or mb["id"] in held)
            last_sync = sync["last_complete_at"] if sync else None
            about = {"mailbox_id": mb["id"], "name": mb["original_address"]}
            if status is MailboxStatus.RECONNECT or (
                # Connected, but without permission (or settings) to read replies.
                sync and mb["connection_state"] == "CONNECTED"
                and sync["status"] == "UNAVAILABLE"
            ):
                attention.append(
                    AttentionItem(kind=AttentionKind.MAILBOX_RECONNECT, **about)
                )
            elif (
                sync
                and mb["connection_state"] == "CONNECTED"
                and (last_sync or mb["created_at"]) < now - SYNC_STALE_AFTER
            ):
                attention.append(
                    AttentionItem(
                        kind=AttentionKind.MAILBOX_NOT_SYNCED,
                        last_sync_at=last_sync,
                        **about,
                    )
                )
            if mb["id"] in held:
                attention.append(
                    AttentionItem(kind=AttentionKind.MAILBOX_ON_HOLD, **about)
                )
            mailboxes.append(
                DashboardMailbox(
                    id=mb["id"],
                    email_address=mb["original_address"],
                    status=status,
                    sent_today=today_sent.get(mb["id"], 0),
                    daily_limit=mb["daily_limit"],
                    totals=counts.of("mailbox_id", mb["id"]),
                    last_sync_at=last_sync,
                )
            )

        campaigns = []
        for c in campaign_rows:
            totals = counts.of("campaign_id", c["id"])
            about = {"campaign_id": c["id"], "name": c["name"]}
            live = c["status"] != "ARCHIVED"
            if live and c["status"] == "ERROR":
                attention.append(
                    AttentionItem(kind=AttentionKind.CAMPAIGN_ERROR, **about)
                )
            elif live and c["stuck"]:
                attention.append(
                    AttentionItem(kind=AttentionKind.CAMPAIGN_STUCK_PREPARING, **about)
                )
            if live and totals.bounce_rate > HIGH_BOUNCE_PERCENT:
                attention.append(
                    AttentionItem(
                        kind=AttentionKind.CAMPAIGN_HIGH_BOUNCE,
                        bounce_rate=totals.bounce_rate,
                        **about,
                    )
                )
            if c["unknown"]:
                attention.append(
                    AttentionItem(
                        kind=AttentionKind.UNKNOWN_OUTCOME, count=c["unknown"], **about
                    )
                )
            # Drafts and archived campaigns only when they have numbers to explain.
            if c["status"] in ("DRAFT", "ARCHIVED") and not any(
                (totals.sent, totals.replies, totals.auto_replies, totals.bounces)
            ):
                continue
            activity = [t for t in (c["last_sent_at"], c["last_reply_at"]) if t]
            campaigns.append(
                DashboardCampaign(
                    id=c["id"],
                    name=c["name"],
                    status=c["status"],
                    totals=totals,
                    last_activity_at=max(activity, default=None),
                )
            )
        if unread:
            attention.append(
                AttentionItem(kind=AttentionKind.UNREAD_REPLIES, count=unread)
            )

        return DashboardOut(
            period=_period(window),
            totals=counts.current,
            previous=counts.previous,
            daily=counts.daily(window),
            attention=attention,
            campaigns=campaigns,
            mailboxes=mailboxes,
            latest_replies=[
                LatestReply(**{**r, "snippet": (r["snippet"] or "").strip()})
                for r in reply_rows
            ],
            open_tracking_supported=opens_tracked,
            sync_times_available=sync_readable,
        )

    # --------------------------------------------------------------- campaign

    def campaign(
        self,
        workspace_id: UUID,
        campaign_id: UUID,
        window_for: WindowFor,
        *,
        needs_timezone: bool = True,
        opens_tracked: bool = False,
    ) -> CampaignAnalytics | None:
        """`needs_timezone` False (all time) saves the round trip that reads it."""
        ids = {"ws": str(workspace_id), "cid": str(campaign_id)}

        def numbers() -> tuple[Window, Counts]:
            stored = None
            if needs_timezone:
                [row] = self._rows(
                    "SELECT defaults->>'timezone' AS timezone "
                    "FROM public.workspaces WHERE id = :ws",
                    ws=ids["ws"],
                )()
                stored = row["timezone"]
            window = window_for(workspace_timezone(stored))
            return window, read_counts(
                self.session,
                workspace_id,
                window,
                group_by=("step_id", "mailbox_id"),
                campaign_ids=[campaign_id],
            )

        found, steps, mailboxes, (window, counts) = read_together(
            self.session,
            self._rows(
                "SELECT id FROM public.campaigns WHERE workspace_id = :ws AND id = :cid",
                **ids,
            ),
            self._rows(
                f"""
                SELECT st.id, {EMAIL_STEP_NUMBER} AS position, st.email_subject
                FROM public.sequence_steps st
                JOIN public.campaign_sequences seq
                  ON seq.workspace_id = st.workspace_id AND seq.id = st.sequence_id
                WHERE seq.workspace_id = :ws AND seq.campaign_id = :cid
                  AND st.kind = 'EMAIL'
                ORDER BY st.position, st.id
                """,
                **ids,
            ),
            self._rows(
                """
                SELECT mb.id, mb.original_address,
                       EXISTS (SELECT 1 FROM public.campaign_mailboxes cm
                               WHERE cm.workspace_id = mb.workspace_id AND cm.active
                                 AND cm.campaign_id = :cid AND cm.mailbox_id = mb.id
                       ) AS sender
                FROM public.mailboxes mb
                WHERE mb.workspace_id = :ws
                ORDER BY mb.original_address, mb.id
                """,
                **ids,
            ),
            numbers,
            scope=scope_statement("app_api", workspace_id),
        )
        if not found:
            return None
        return CampaignAnalytics(
            campaign_id=campaign_id,
            period=_period(window),
            totals=counts.current,
            previous=counts.previous if window.days else None,
            steps=[
                CampaignStepMetrics(
                    step_id=s["id"],
                    position=s["position"],
                    subject=s["email_subject"],
                    totals=counts.of("step_id", s["id"]),
                )
                for s in steps
            ],
            # Its senders, and any former sender with numbers in the period.
            mailboxes=[
                CampaignMailboxMetrics(
                    mailbox_id=mb["id"],
                    email_address=mb["original_address"],
                    totals=counts.of("mailbox_id", mb["id"]),
                )
                for mb in mailboxes
                if mb["sender"] or mb["id"] in counts.groups["mailbox_id"]
            ],
            open_tracking_supported=opens_tracked,
        )


def _mailbox_status(mailbox: dict[str, Any], *, on_hold: bool) -> MailboxStatus:
    if mailbox["connection_state"] == "RECONNECT_REQUIRED":
        return MailboxStatus.RECONNECT
    if mailbox["connection_state"] != "CONNECTED":
        return MailboxStatus.DISCONNECTED
    return MailboxStatus.ON_HOLD if on_hold else MailboxStatus.CONNECTED
