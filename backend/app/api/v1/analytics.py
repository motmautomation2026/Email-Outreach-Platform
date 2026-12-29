from __future__ import annotations

from datetime import date
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app.api.deps import WorkspaceContext, get_db
from app.core.permissions import require_permission
from app.modules.analytics.activity import (
    DEFAULT_LIMIT,
    MAX_LIMIT,
    CampaignActivityService,
)
from app.modules.analytics.export import CampaignActivityExportService
from app.modules.analytics.schemas import (
    ActivityExportFormat,
    CampaignActivityPage,
    CampaignActivityStatus,
    CampaignActivityType,
    CampaignAnalytics,
    DashboardOut,
    Period,
)
from app.modules.analytics.service import AnalyticsService

router = APIRouter()


_START = Query(default=None, description="First day (custom), workspace timezone")
_END = Query(default=None, description="Last day (custom), inclusive")


@router.get("/dashboard", response_model=DashboardOut)
def get_dashboard(
    period: Period = Query(default=Period.LAST_7_DAYS),
    start_date: date | None = _START,
    end_date: date | None = _END,
    context: WorkspaceContext = Depends(require_permission("product.read")),
    db: Session = Depends(get_db),
) -> DashboardOut:
    """Everything the dashboard shows, in one request (docs/product/METRICS.md)."""
    return AnalyticsService(db).dashboard(
        context, period=period, start_date=start_date, end_date=end_date
    )


@router.get("/campaigns/{campaign_id}", response_model=CampaignAnalytics)
def get_campaign_analytics(
    campaign_id: UUID,
    period: Period = Query(default=Period.ALL),
    start_date: date | None = _START,
    end_date: date | None = _END,
    context: WorkspaceContext = Depends(require_permission("product.read")),
    db: Session = Depends(get_db),
) -> CampaignAnalytics:
    """The same numbers for one campaign, by step and by mailbox."""
    return AnalyticsService(db).campaign(
        context, campaign_id, period=period, start_date=start_date, end_date=end_date
    )


@router.get("/campaigns/{campaign_id}/activity", response_model=CampaignActivityPage)
def get_campaign_activity(
    campaign_id: UUID,
    type: CampaignActivityType | None = Query(
        default=None, description="Only this kind of activity"
    ),
    status: CampaignActivityStatus | None = Query(
        default=None, description="Only activity with this outcome status"
    ),
    start_date: date | None = Query(
        default=None, description="First day, campaign timezone"
    ),
    end_date: date | None = Query(
        default=None, description="Last day, campaign timezone, inclusive"
    ),
    q: str | None = Query(
        default=None,
        max_length=100,
        description="Search recipient email or subject",
    ),
    limit: int = Query(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    cursor: str | None = Query(default=None, max_length=512),
    context: WorkspaceContext = Depends(require_permission("product.read")),
    db: Session = Depends(get_db),
) -> CampaignActivityPage:
    """Newest-first history of what happened in one campaign."""
    return CampaignActivityService(db).get_activity(
        context,
        campaign_id,
        activity_type=type,
        status=status,
        start_date=start_date,
        end_date=end_date,
        q=q,
        limit=limit,
        cursor=cursor,
    )


# POST: it writes an audit event, and the web client never repeats a POST by itself.
@router.post(
    "/campaigns/{campaign_id}/activity/export", response_class=StreamingResponse
)
def export_campaign_activity(
    campaign_id: UUID,
    format: ActivityExportFormat = Query(default=ActivityExportFormat.PER_STEP),
    type: CampaignActivityType | None = Query(default=None),
    status: CampaignActivityStatus | None = Query(default=None),
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    q: str | None = Query(default=None, max_length=100),
    context: WorkspaceContext = Depends(require_permission("product.read")),
    db: Session = Depends(get_db),
) -> StreamingResponse:
    """The campaign's emails as CSV. The filters are the ones of the activity list."""
    export = CampaignActivityExportService(db).export(
        context,
        campaign_id,
        format=format,
        activity_type=type,
        status=status,
        start_date=start_date,
        end_date=end_date,
        q=q,
    )
    return StreamingResponse(
        export.chunks(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(export.filename)}",
            "Cache-Control": "no-store",
        },
    )
