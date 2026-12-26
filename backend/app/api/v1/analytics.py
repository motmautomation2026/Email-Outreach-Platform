from __future__ import annotations

from datetime import date
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.api.deps import WorkspaceContext, get_db
from app.core.permissions import require_permission
from app.modules.analytics.activity import (
    DEFAULT_LIMIT,
    MAX_LIMIT,
    CampaignActivityService,
)
from app.modules.analytics.schemas import (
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
    start_date: str | None = Query(
        default=None, description="Window start in YYYY-MM-DD format"
    ),
    end_date: str | None = Query(
        default=None, description="Window end in YYYY-MM-DD format"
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
