from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from app.api.deps import WorkspaceContext
from app.core.config import Settings
from app.core.errors import AppError
from app.modules.analytics.metrics import ALL_TIME, Window, day_window
from app.modules.analytics.repository import AnalyticsRepository, WindowFor
from app.modules.analytics.schemas import CampaignAnalytics, DashboardOut, Period
from app.modules.tracking.pixel import open_tracking_ready

MAX_DATE_RANGE_DAYS = 365
_DAYS = {Period.TODAY: 1, Period.LAST_7_DAYS: 7, Period.LAST_30_DAYS: 30}


def _invalid(message: str) -> AppError:
    return AppError("validation_error", message, status_code=422)


def period_window(
    period: Period, start_date: date | None, end_date: date | None, now: datetime
) -> WindowFor:
    """The period's days, in whatever timezone the workspace turns out to have."""
    if period is Period.CUSTOM:
        if start_date is None or end_date is None:
            raise _invalid("A custom period needs start_date and end_date")
        if start_date > end_date:
            raise _invalid("start_date cannot be later than end_date")
        if (end_date - start_date).days >= MAX_DATE_RANGE_DAYS:
            raise _invalid(f"A period can be at most {MAX_DATE_RANGE_DAYS} days")
        if start_date.year < 2000 or end_date.year > 2100:
            raise _invalid("The period is out of range")

    def window(timezone: str) -> Window:
        if period is Period.ALL:
            return replace(ALL_TIME, timezone=timezone)
        if start_date and end_date and period is Period.CUSTOM:
            return day_window(start_date, end_date, timezone, now)
        today = now.astimezone(ZoneInfo(timezone)).date()
        first = today - timedelta(days=_DAYS[period] - 1)
        return day_window(first, today, timezone, now)

    return window


class AnalyticsService:
    def __init__(self, session: Session) -> None:
        self.repository = AnalyticsRepository(session)

    def dashboard(
        self,
        context: WorkspaceContext,
        *,
        period: Period = Period.LAST_7_DAYS,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> DashboardOut:
        if period is Period.ALL:
            raise _invalid("The dashboard needs a period to compare")
        now = datetime.now(UTC)
        return self.repository.dashboard(
            context.workspace_id,
            period_window(period, start_date, end_date, now),
            now=now,
            opens_tracked=open_tracking_ready(Settings.current()),
        )

    def campaign(
        self,
        context: WorkspaceContext,
        campaign_id: UUID,
        *,
        period: Period = Period.ALL,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> CampaignAnalytics:
        result = self.repository.campaign(
            context.workspace_id,
            campaign_id,
            period_window(period, start_date, end_date, datetime.now(UTC)),
            needs_timezone=period is not Period.ALL,
            opens_tracked=open_tracking_ready(Settings.current()),
        )
        if result is None:
            raise AppError("not_found", "Campaign not found", status_code=404)
        return result
