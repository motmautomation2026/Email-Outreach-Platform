from __future__ import annotations

from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.api.deps import WorkspaceContext
from app.core.audit import record_user_audit
from app.core.config import Settings
from app.core.errors import AppError
from app.db.read_together import read_together
from app.modules.campaigns.cc_recipients import max_recipients_per_email
from app.modules.rate_limit.schemas import RatePolicySpec, RateScopeKind

# The unit the send path reserves capacity in (sending/service.py CAPACITY_UNIT;
# a test keeps the two equal).
MAILBOX_LIMIT_UNIT = "MESSAGE"
# A mailbox's volume limit is one MAILBOX-kind row over this window. New rows are
# CALENDAR_DAY (I-122), always named: the column's default stays ROLLING, for the
# windows a calendar day does not fit.
DAILY_WINDOW_SECONDS = 86_400
MIN_DAILY_CAP = 1
MAX_DAILY_CAP = 500
MAX_SPACING_SECONDS = 3_600
# A MAILBOX policy only counts as a volume cap when its window is at least this
# long. A short window (say 1 message per 10 s) paces a mailbox but would still
# allow thousands of emails a day.
MIN_CAP_WINDOW_SECONDS = 3_600


def has_mailbox_volume_cap(policies: list[RatePolicySpec]) -> bool:
    """Whether the policies resolved for a send include a real per-mailbox cap.

    The send path refuses to send without one: a mailbox must never be
    unlimited because a row is missing.
    """
    return any(
        p.kind == RateScopeKind.MAILBOX and p.window_seconds >= MIN_CAP_WINDOW_SECONDS
        for p in policies
    )


# Whatever its window_kind: until migration 0063 a mailbox still has its ROLLING row,
# and inserting beside it would give the mailbox two limits.
_UPDATE_LIMIT = text(
    """
    UPDATE public.tenant_rate_policies
    SET limit_value = :limit_value, min_spacing_seconds = :min_spacing_seconds
    WHERE workspace_id = :workspace_id AND mailbox_id = :mailbox_id
      AND kind = 'MAILBOX' AND unit = :unit AND window_seconds = :window_seconds
    RETURNING limit_value, min_spacing_seconds
    """
)

_UPSERT_LIMIT = text(
    """
    INSERT INTO public.tenant_rate_policies
        (workspace_id, mailbox_id, kind, unit, window_seconds, limit_value,
         window_kind, min_spacing_seconds)
    VALUES
        (:workspace_id, :mailbox_id, 'MAILBOX', :unit, :window_seconds,
         :limit_value, 'CALENDAR_DAY', :min_spacing_seconds)
    ON CONFLICT (workspace_id, mailbox_id, unit, window_seconds, window_kind)
        WHERE kind = 'MAILBOX'
    DO UPDATE SET limit_value = EXCLUDED.limit_value,
                  min_spacing_seconds = EXCLUDED.min_spacing_seconds
    RETURNING limit_value, min_spacing_seconds
    """
)

_INSERT_DEFAULT_LIMIT = text(
    """
    INSERT INTO public.tenant_rate_policies
        (workspace_id, mailbox_id, kind, unit, window_seconds, limit_value,
         window_kind, min_spacing_seconds)
    VALUES
        (:workspace_id, :mailbox_id, 'MAILBOX', :unit, :window_seconds,
         :limit_value, 'CALENDAR_DAY', :min_spacing_seconds)
    ON CONFLICT DO NOTHING
    """
)


def insert_default_mailbox_limit(
    session: Session,
    *,
    workspace_id: UUID,
    mailbox_id: UUID,
    settings: Settings | None = None,
) -> None:
    """Give a mailbox its default limit unless it already has one (idempotent).

    Called in the same transaction that creates the mailbox, by the role that
    creates it, so a mailbox never exists without a limit.
    """
    settings = settings or Settings.current()
    session.execute(
        _INSERT_DEFAULT_LIMIT,
        {
            "workspace_id": str(workspace_id),
            "mailbox_id": str(mailbox_id),
            "unit": MAILBOX_LIMIT_UNIT,
            "window_seconds": DAILY_WINDOW_SECONDS,
            "limit_value": settings.mailbox_default_daily_cap,
            "min_spacing_seconds": settings.mailbox_default_min_spacing_seconds,
        },
    )


class MailboxLimitsIn(BaseModel):
    daily_cap: int = Field(ge=MIN_DAILY_CAP, le=MAX_DAILY_CAP)
    min_spacing_seconds: int = Field(ge=0, le=MAX_SPACING_SECONDS)


class MailboxLimitsOut(BaseModel):
    # None when the mailbox has no limit row: it cannot send until one is set.
    daily_cap: int | None
    min_spacing_seconds: int | None
    configured: bool
    default_daily_cap: int
    default_min_spacing_seconds: int
    max_daily_cap: int = MAX_DAILY_CAP
    max_spacing_seconds: int = MAX_SPACING_SECONDS


class MailboxLimitsService:
    """Reads and changes one mailbox's sending limit, as the API role.

    Row-level security does the authorizing (MANAGER and above, this
    workspace's MAILBOX-kind rows); this only validates and reads back.
    """

    def __init__(self, session: Session, settings: Settings | None = None) -> None:
        self.session = session
        self.settings = settings or Settings.current()

    def _require_mailbox(self, workspace_id: UUID, mailbox_id: UUID) -> None:
        row = self.session.execute(
            text(
                "SELECT 1 FROM public.mailboxes "
                "WHERE workspace_id = :workspace_id AND id = :mailbox_id"
            ),
            {"workspace_id": str(workspace_id), "mailbox_id": str(mailbox_id)},
        ).first()
        if row is None:
            raise AppError("not_found", "Mailbox not found", status_code=404)

    def _out(self, row: Any | None) -> MailboxLimitsOut:
        return MailboxLimitsOut(
            daily_cap=row["limit_value"] if row else None,
            min_spacing_seconds=row["min_spacing_seconds"] if row else None,
            configured=row is not None,
            default_daily_cap=self.settings.mailbox_default_daily_cap,
            default_min_spacing_seconds=self.settings.mailbox_default_min_spacing_seconds,
        )

    def get(self, context: WorkspaceContext, mailbox_id: UUID) -> MailboxLimitsOut:
        _, row = read_together(
            self.session,
            lambda: self._require_mailbox(context.workspace_id, mailbox_id),
            lambda: self._limit_row(context.workspace_id, mailbox_id),
        )
        return self._out(row)

    def _limit_row(self, workspace_id: UUID, mailbox_id: UUID) -> Any | None:
        return (
            self.session.execute(
                text(
                    """
                    SELECT limit_value, min_spacing_seconds
                    FROM public.tenant_rate_policies
                    WHERE workspace_id = :workspace_id AND mailbox_id = :mailbox_id
                      AND kind = 'MAILBOX' AND unit = :unit
                      AND window_seconds = :window_seconds
                    ORDER BY limit_value
                    LIMIT 1
                    """
                ),
                {
                    "workspace_id": str(workspace_id),
                    "mailbox_id": str(mailbox_id),
                    "unit": MAILBOX_LIMIT_UNIT,
                    "window_seconds": DAILY_WINDOW_SECONDS,
                },
            )
            .mappings()
            .first()
        )

    def _refuse_below_copied_campaigns(
        self, workspace_id: UUID, mailbox_id: UUID, daily_cap: int
    ) -> None:
        """ADR-0027 D7: a mailbox limit counts recipients. Below the To + CC + BCC
        of an activated campaign's emails, the limiter could never send them, so
        the save is refused. Drafts are checked by preflight at activation."""
        campaigns = self.session.execute(
            text(
                """
                SELECT c.name, c.email_cc, c.email_bcc,
                       COALESCE(pg_catalog.array_agg(pg_catalog.jsonb_build_object(
                           'kind', ss.kind, 'email_cc_mode', ss.email_cc_mode,
                           'email_cc', ss.email_cc, 'email_bcc', ss.email_bcc))
                         FILTER (WHERE ss.id IS NOT NULL), '{}') AS steps
                FROM public.campaign_mailboxes cm
                JOIN public.campaigns c
                  ON c.workspace_id = cm.workspace_id AND c.id = cm.campaign_id
                LEFT JOIN public.sequence_steps ss
                  ON ss.workspace_id = c.workspace_id
                 AND ss.sequence_id = c.activated_sequence_id
                WHERE cm.workspace_id = :workspace_id AND cm.mailbox_id = :mailbox_id
                  AND c.status IN ('SCHEDULED', 'RUNNING', 'PAUSED')
                GROUP BY c.id, c.name, c.email_cc, c.email_bcc
                """
            ),
            {"workspace_id": str(workspace_id), "mailbox_id": str(mailbox_id)},
        ).mappings()
        blocked = sorted(
            (row["name"], needed)
            for row in campaigns
            if (
                needed := max_recipients_per_email(
                    row["email_cc"], row["email_bcc"], row["steps"]
                )
            )
            > daily_cap
        )
        if blocked:
            names = ", ".join(f"{name} ({n} recipients)" for name, n in blocked)
            raise AppError(
                "state_conflict",
                f"This limit is too low for emails with CC/BCC in: {names}. Each "
                "email counts every recipient, so it could never be sent. Raise "
                "the limit, or remove CC/BCC from those campaigns first.",
                status_code=409,
            )

    def set(
        self, context: WorkspaceContext, mailbox_id: UUID, payload: MailboxLimitsIn
    ) -> MailboxLimitsOut:
        self._require_mailbox(context.workspace_id, mailbox_id)
        self._refuse_below_copied_campaigns(
            context.workspace_id, mailbox_id, payload.daily_cap
        )
        params = {
            "workspace_id": str(context.workspace_id),
            "mailbox_id": str(mailbox_id),
            "unit": MAILBOX_LIMIT_UNIT,
            "window_seconds": DAILY_WINDOW_SECONDS,
            "limit_value": payload.daily_cap,
            "min_spacing_seconds": payload.min_spacing_seconds,
        }
        row = (
            self.session.execute(_UPDATE_LIMIT, params).mappings().first()
            or self.session.execute(_UPSERT_LIMIT, params).mappings().first()
        )
        record_user_audit(
            self.session,
            context,
            action="mailbox.limits_updated",
            target_type="mailbox",
            target_id=mailbox_id,
            after_state={
                "daily_cap": payload.daily_cap,
                "min_spacing_seconds": payload.min_spacing_seconds,
            },
        )
        return self._out(row)
