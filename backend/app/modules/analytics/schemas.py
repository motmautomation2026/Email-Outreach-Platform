from __future__ import annotations

from datetime import date, datetime
from enum import StrEnum
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.modules.analytics.metrics import DailyCount, MetricTotals


class Period(StrEnum):
    TODAY = "today"
    LAST_7_DAYS = "7d"
    LAST_30_DAYS = "30d"
    CUSTOM = "custom"
    ALL = "all"  # campaign analytics only


class PeriodOut(BaseModel):
    """Calendar days in `timezone`; both None for all time."""

    start_date: date | None
    end_date: date | None
    timezone: str


class AttentionKind(StrEnum):
    WORKSPACE_ON_HOLD = "WORKSPACE_ON_HOLD"
    MAILBOX_ON_HOLD = "MAILBOX_ON_HOLD"
    MAILBOX_RECONNECT = "MAILBOX_RECONNECT"
    MAILBOX_NOT_SYNCED = "MAILBOX_NOT_SYNCED"
    CAMPAIGN_ERROR = "CAMPAIGN_ERROR"
    CAMPAIGN_STUCK_PREPARING = "CAMPAIGN_STUCK_PREPARING"
    CAMPAIGN_HIGH_BOUNCE = "CAMPAIGN_HIGH_BOUNCE"
    UNKNOWN_OUTCOME = "UNKNOWN_OUTCOME"
    UNREAD_REPLIES = "UNREAD_REPLIES"


class AttentionItem(BaseModel):
    kind: AttentionKind
    mailbox_id: UUID | None = None
    campaign_id: UUID | None = None
    # The mailbox address or campaign name.
    name: str | None = None
    count: int | None = None
    bounce_rate: float | None = None
    # MAILBOX_NOT_SYNCED: None if it never finished a sync.
    last_sync_at: datetime | None = None


class DashboardCampaign(BaseModel):
    id: UUID
    name: str
    status: str
    totals: MetricTotals
    last_activity_at: datetime | None


class MailboxStatus(StrEnum):
    CONNECTED = "CONNECTED"
    ON_HOLD = "ON_HOLD"
    RECONNECT = "RECONNECT"
    DISCONNECTED = "DISCONNECTED"


class DashboardMailbox(BaseModel):
    id: UUID
    email_address: str
    status: MailboxStatus
    sent_today: int
    daily_limit: int | None
    totals: MetricTotals
    last_sync_at: datetime | None


class LatestReply(BaseModel):
    conversation_id: UUID
    campaign_id: UUID
    campaign_name: str
    sender_name: str | None
    sender_email: str
    snippet: str
    received_at: datetime


class DashboardOut(BaseModel):
    period: PeriodOut
    totals: MetricTotals
    previous: MetricTotals
    daily: list[DailyCount]
    attention: list[AttentionItem]
    campaigns: list[DashboardCampaign]
    mailboxes: list[DashboardMailbox]
    latest_replies: list[LatestReply]
    open_tracking_supported: bool
    # False until migration 0060 is applied: last_sync_at is then always None.
    sync_times_available: bool


class CampaignStepMetrics(BaseModel):
    step_id: UUID
    position: int  # the Nth email
    subject: str | None
    totals: MetricTotals


class CampaignMailboxMetrics(BaseModel):
    mailbox_id: UUID
    email_address: str
    totals: MetricTotals


class CampaignAnalytics(BaseModel):
    campaign_id: UUID
    period: PeriodOut
    totals: MetricTotals
    previous: MetricTotals | None
    steps: list[CampaignStepMetrics]
    mailboxes: list[CampaignMailboxMetrics]
    open_tracking_supported: bool


class CampaignActivityType(StrEnum):
    SENT = "SENT"
    OPENED = "OPENED"
    BOUNCED = "BOUNCED"
    REPLIED = "REPLIED"
    UNSUBSCRIBED = "UNSUBSCRIBED"
    COMPLAINED = "COMPLAINED"
    FAILED = "FAILED"


class CampaignActivityStatus(StrEnum):
    SUCCESS = "SUCCESS"
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"


class ActivityExportFormat(StrEnum):
    PER_STEP = "per_step"
    PER_LEAD = "per_lead"


class CampaignActivityItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(description="Stable identifier: <type>:<source row id>")
    type: CampaignActivityType
    status: CampaignActivityStatus
    occurred_at: datetime
    recipient_email: str | None = None
    lead_id: UUID | None = None
    message_id: UUID | None = None
    subject: str | None = None
    step_position: int | None = Field(default=None, description="The Nth email")
    detail: str | None = None
    open_count: int | None = Field(default=None, ge=0)


class CampaignActivityPage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    campaign_id: UUID
    items: list[CampaignActivityItem] = Field(default_factory=list)
    next_cursor: str | None = None
    has_more: bool = False
    counts_by_type: dict[str, int] | None = Field(
        default=None,
        description="Per-type totals for the current search, status and date "
        "filters (ignores the type filter). Only present on the first page.",
    )
    timezone: str = Field(
        description="The date filters are whole days in this timezone"
    )
    has_emails: bool = Field(
        default=False,
        description="The campaign has emails, sent or not yet, whatever the filters",
    )
    click_tracking_supported: bool = False
    delivery_confirmation_supported: bool = False
