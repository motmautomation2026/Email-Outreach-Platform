"""Campaign leads sheet (I-87, ADR-0026 §6): every lead of a campaign with its
status, inline edit through the lead service, and remove-from-campaign."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field, field_validator
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.api.deps import WorkspaceContext
from app.core.audit import record_user_audit
from app.core.errors import AppError
from app.core.permissions import has_permission
from app.db.read_together import read_together
from app.modules.analytics.metrics import ALL_TIME, read_counts
from app.modules.campaigns.schemas import CampaignListStats, PreflightIssue
from app.modules.leads.fields import PROFILE_FIELD_NAMES
from app.modules.leads.service import LeadService
from app.modules.personalization.version import CAMPAIGN_TYPE_STANDARD
from app.modules.templates.variables import (
    VARIABLE_ALIASES,
    parse_and_validate_variables,
)
from app.schemas.leads import LeadOut, LeadUpdateIn

SheetStatus = Literal[
    "WILL_SEND",
    "SENT",
    "REPLIED",
    "BOUNCED",
    "UNSUBSCRIBED",
    "EXCLUDED",
    "REMOVED",
    "DELETED",
]
# current: still in the campaign (the default); removed: removed from it or deleted
# (erased) since; excluded: not added at capture; all: everything (I-93).
SheetView = Literal["current", "removed", "excluded", "all"]
_VIEW_STATUSES: dict[str, tuple[str, ...]] = {
    "current": ("WILL_SEND", "SENT", "REPLIED", "BOUNCED", "UNSUBSCRIBED"),
    "removed": ("REMOVED", "DELETED"),
    "excluded": ("EXCLUDED",),
}
SheetSort = Literal[
    "added_at", "email", "first_name", "last_name", "company", "status", "last_activity"
]
MAX_PAGE = 200
MAX_REMOVE = 1000
EDITABLE_STATUSES = ("DRAFT", "PAUSED")
NOT_EDITABLE_MESSAGE = "Pause the campaign to edit leads"
# Columns the sheet always shows; anything else the sequence uses is added.
_FIXED = ("email", "first_name", "last_name", "company", "phone")
_SORT_SQL = {
    "added_at": "r.added_at",
    "email": "r.email",
    "first_name": "lower(r.first_name)",
    "last_name": "lower(r.last_name)",
    "company": "lower(r.company)",
    "status": "r.status_rank",
    "last_activity": "r.last_activity_at",
}


class SheetColumn(BaseModel):
    key: str  # a lead field name, or "custom.<name>"
    label: str


class SheetSource(BaseModel):
    id: UUID
    name: str


class SheetCounts(BaseModel):
    total: int = 0
    will_send: int = 0
    sent: int = 0
    replied: int = 0
    bounced: int = 0
    unsubscribed: int = 0
    excluded: int = 0
    removed: int = 0
    deleted: int = 0


class SheetRow(BaseModel):
    lead_id: UUID
    lead_version: int
    email: str
    first_name: str | None
    last_name: str | None
    company: str | None
    phone: str | None
    values: dict[str, Any]
    custom_fields: dict[str, Any]
    status: SheetStatus
    exclusion_reason: str | None
    source: str | None
    added_at: datetime
    last_activity_at: datetime | None
    removed_at: datetime | None
    removed_by: UUID | None
    # REMOVED/DELETED only: removed (from this campaign), archived (after capture,
    # so never enrolled) or deleted (erased everywhere).
    removal_reason: Literal["removed", "archived", "deleted"] | None = None
    # ADR-0027 D9: the sequence stopped because a bounce on a CC'd email named
    # no recipient. Shown as "Bounce, recipient unclear" for review.
    bounce_recipient_unclear: bool = False
    erased: bool


class CampaignLeadsSheetOut(BaseModel):
    campaign_status: str
    editable: bool
    read_only_reason: str | None
    can_remove: bool
    # "Refresh lead data" is offered (I-118).
    can_refresh: bool = False
    # Variables that are blank for leads still to be emailed.
    empty_variables: list[PreflightIssue] = []
    columns: list[SheetColumn]
    sources: list[SheetSource]
    counts: SheetCounts
    total: int
    limit: int
    offset: int
    rows: list[SheetRow]


class CampaignLeadUpdateIn(LeadUpdateIn):
    @field_validator("email")
    @classmethod
    def _email_read_only(cls, value: str | None) -> str | None:
        if value is not None:
            # The recipient address is bound at capture (ADR-0026 §6).
            raise ValueError(
                "The email address can't be changed in a campaign. Change it on "
                "the Leads page and add the lead to a new campaign."
            )
        return value


class CampaignLeadsRemoveIn(BaseModel):
    lead_ids: list[UUID] = Field(min_length=1, max_length=MAX_REMOVE)


class CampaignLeadsRefreshOut(BaseModel):
    queued: bool = True


class CampaignLeadsRemoveOut(BaseModel):
    requested: int
    removing: int
    skipped: int


# The campaign's leads, one row per lead: the activation (or draft) audience and
# the supplements of the current activation. A lead in two audiences (excluded
# from a supplement as already enrolled) keeps its accepted row. Takes :cids, so
# the campaigns list can count many campaigns at once (I-94).
_ROWS_CTE = """
WITH c AS (
    SELECT id, workspace_id, activation_id,
           COALESCE(activated_audience_id, draft_audience_id) AS base_audience_id
    FROM campaigns
    WHERE workspace_id = :ws AND id = ANY(CAST(:cids AS uuid[]))
),
auds AS (
    SELECT a.id, a.revision
    FROM campaign_audiences a JOIN c
      ON a.workspace_id = c.workspace_id AND a.campaign_id = c.id
    WHERE a.id = c.base_audience_id
       -- to_jsonb: resuming reads this too, and must work before 0043 adds kind.
       OR (pg_catalog.to_jsonb(a) ->> 'kind' = 'SUPPLEMENT' AND a.status = 'READY'
           AND c.activation_id IS NOT NULL
           AND EXISTS (SELECT 1 FROM campaign_planning_jobs j
                       WHERE j.workspace_id = a.workspace_id
                         AND j.audience_id = a.id
                         AND j.activation_id = c.activation_id))
),
members AS (
    SELECT DISTINCT ON (am.campaign_id, am.lead_id)
           am.campaign_id, am.id AS member_id, am.lead_id, am.address_id,
           am.audience_id, am.capture_ordinal,
           am.eligibility_status, am.exclusion_reason, am.created_at AS added_at
    FROM campaign_audience_members am
    JOIN auds ON auds.id = am.audience_id
    WHERE am.workspace_id = :ws AND am.campaign_id = ANY(CAST(:cids AS uuid[]))
    ORDER BY am.campaign_id, am.lead_id, (am.eligibility_status <> 'ACCEPTED'),
             auds.revision
),
sent AS (
    SELECT enrollment_id, count(*) AS sent_count, max(accepted_at) AS last_sent_at
    FROM messages
    WHERE workspace_id = :ws AND campaign_id = ANY(CAST(:cids AS uuid[]))
      AND status = 'SENT'
    GROUP BY enrollment_id
),
outcomes AS (
    SELECT o.enrollment_id,
           bool_or(o.kind IN ('UNSUBSCRIBED', 'COMPLAINT')) AS unsubscribed,
           bool_or(o.kind = 'HARD_BOUNCE') AS bounced,
           bool_or(o.kind = 'REPLIED') AS replied,
           max(o.occurred_at) AS last_outcome_at
    FROM recipient_outcomes o
    JOIN campaign_enrollments oe
      ON oe.workspace_id = o.workspace_id AND oe.id = o.enrollment_id
    WHERE o.workspace_id = :ws AND oe.campaign_id = ANY(CAST(:cids AS uuid[]))
    GROUP BY o.enrollment_id
),
rows AS (
    SELECT m.*, l.version AS lead_version, l.original_address AS email,
           l.first_name, l.last_name, l.company, l.phone, l.title,
           {profile_columns}, l.custom_fields,
           l.erased_at IS NOT NULL AS erased, l.erased_at,
           l.archived_at AS lead_archived_at,
           e.updated_at AS enrollment_updated_at,
           e.stop_reason = 'BOUNCE_RECIPIENT_UNCLEAR' AS bounce_recipient_unclear,
           GREATEST(s.last_sent_at, oc.last_outcome_at) AS last_activity_at,
           CASE
               WHEN l.erased_at IS NOT NULL OR e.stop_reason = 'ERASED' THEN 'deleted'
               WHEN e.stop_reason = 'REMOVED' THEN 'removed'
               -- Archived after capture: planning skips it (I-92).
               WHEN e.id IS NULL AND m.eligibility_status = 'ACCEPTED'
                    AND l.status = 'ARCHIVED' THEN 'archived'
           END AS removal_reason,
           CASE
               WHEN l.erased_at IS NOT NULL OR e.stop_reason = 'ERASED' THEN 'DELETED'
               WHEN e.stop_reason = 'REMOVED' THEN 'REMOVED'
               WHEN m.eligibility_status <> 'ACCEPTED' THEN 'EXCLUDED'
               WHEN e.id IS NULL AND l.status = 'ARCHIVED' THEN 'REMOVED'
               -- Unsubscribed by reply/complaint, or suppressed after capture
               -- (then never sent to, and skipped at enroll if not yet enrolled).
               WHEN oc.unsubscribed OR EXISTS (
                   SELECT 1 FROM suppressions sp
                   WHERE sp.workspace_id = :ws AND sp.address_id = m.address_id
                     AND sp.status = 'ACTIVE'
               ) THEN 'UNSUBSCRIBED'
               WHEN oc.bounced THEN 'BOUNCED'
               WHEN oc.replied THEN 'REPLIED'
               WHEN s.sent_count > 0 THEN 'SENT'
               ELSE 'WILL_SEND'
           END AS status
    FROM members m
    JOIN leads l ON l.workspace_id = :ws AND l.id = m.lead_id
    LEFT JOIN campaign_enrollments e
      ON e.workspace_id = :ws AND e.campaign_id = m.campaign_id
     AND e.audience_member_id = m.member_id
    LEFT JOIN sent s ON s.enrollment_id = e.id
    LEFT JOIN outcomes oc ON oc.enrollment_id = e.id
),
ranked AS (
    SELECT rows.*,
           array_position(ARRAY['WILL_SEND','SENT','REPLIED','BOUNCED',
                                'UNSUBSCRIBED','EXCLUDED','REMOVED','DELETED'],
                          status)
               AS status_rank
    FROM rows
)
"""


# Leads still in the campaign: waiting to be emailed or already emailed. The same
# statuses the Audience card's "will be emailed" / "already emailed" add up (I-94).
_IN_CAMPAIGN = ("WILL_SEND", "SENT", "REPLIED", "BOUNCED")

_LIST_STATS_SQL = """
SELECT campaign_id, count(*) AS in_campaign
FROM ranked WHERE status = ANY(CAST(:in_campaign AS text[]))
GROUP BY campaign_id
"""


def campaign_list_stats(
    session: Session,
    workspace_id: UUID,
    campaign_ids: list[UUID],
    *,
    opens_tracked: bool,
) -> dict[UUID, CampaignListStats]:
    """The campaigns list card numbers for many campaigns, read together (I-94). The
    rates are the ones of campaign analytics, for all time."""
    if not campaign_ids:
        return {}
    cte = _ROWS_CTE.format(
        profile_columns=", ".join(f"l.{n}" for n in PROFILE_FIELD_NAMES)
    )
    in_campaign, counts = read_together(
        session,
        lambda: {
            row[0]: int(row[1])
            for row in session.execute(
                text(cte + _LIST_STATS_SQL),
                {
                    "ws": str(workspace_id),
                    "cids": [str(i) for i in campaign_ids],
                    "in_campaign": list(_IN_CAMPAIGN),
                },
            )
        },
        lambda: read_counts(
            session,
            workspace_id,
            ALL_TIME,
            group_by=["campaign_id"],
            campaign_ids=campaign_ids,
        ),
    )
    out: dict[UUID, CampaignListStats] = {}
    for campaign_id in campaign_ids:
        n = counts.of("campaign_id", campaign_id)
        out[campaign_id] = CampaignListStats(
            in_campaign=in_campaign.get(campaign_id, 0),
            sent=n.sent,
            bounced=n.bounces,
            leads_emailed=n.contacted,
            replied=n.replies,
            opened=n.opens,
            reply_rate=n.reply_rate,
            open_rate=n.open_rate,
            open_tracking_supported=opens_tracked,
        )
    return out


class CampaignLeadsSheetService:
    def __init__(self, session: Session) -> None:
        self.session = session

    # ------------------------------------------------------------------ read

    def get_sheet(
        self,
        context: WorkspaceContext,
        campaign_id: UUID,
        *,
        q: str | None = None,
        status: SheetStatus | None = None,
        view: SheetView = "current",
        source_id: UUID | None = None,
        sort: SheetSort = "added_at",
        direction: Literal["asc", "desc"] = "asc",
        limit: int = 50,
        offset: int = 0,
    ) -> CampaignLeadsSheetOut:
        limit = max(1, min(limit, MAX_PAGE))
        offset = max(0, offset)
        cte = _ROWS_CTE.format(
            profile_columns=", ".join(f"l.{n}" for n in PROFILE_FIELD_NAMES)
        )
        params: dict[str, Any] = {
            "ws": str(context.workspace_id),
            "cid": str(campaign_id),
            "cids": [str(campaign_id)],
        }

        base_params = dict(params)
        counts_sql = text(
            cte + "SELECT status, count(*) AS n FROM ranked GROUP BY status"
        )

        where = ["TRUE"]
        if q and q.strip():
            where.append(
                "(r.email ILIKE :q OR r.first_name ILIKE :q OR r.last_name ILIKE :q"
                " OR r.company ILIKE :q)"
            )
            escaped = (
                q.strip().replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_")
            )
            params["q"] = f"%{escaped}%"
        if status:  # an explicit status wins over the view
            where.append("r.status = :status")
            params["status"] = status
        elif view != "all":
            where.append("r.status = ANY(CAST(:view_statuses AS text[]))")
            params["view_statuses"] = list(_VIEW_STATUSES[view])
        if source_id:
            where.append(
                "EXISTS (SELECT 1 FROM lead_list_memberships lm"
                " WHERE lm.workspace_id = :ws AND lm.list_id = :source_id"
                " AND lm.lead_id = r.lead_id)"
            )
            params["source_id"] = str(source_id)
        order = (
            f"{_SORT_SQL[sort]} {'DESC' if direction == 'desc' else 'ASC'} NULLS LAST,"
            " r.capture_ordinal, r.lead_id"
        )
        params.update(limit=limit, offset=offset)
        page_sql = (
            cte
            + f"""
            , page AS (
                SELECT r.*, count(*) OVER () AS full_count
                FROM ranked r
                WHERE {" AND ".join(where)}
                ORDER BY {order}
                LIMIT :limit OFFSET :offset
            )
            SELECT p.*,
                   (SELECT string_agg(ll.name, ', ' ORDER BY ll.name)
                    FROM audience_capture_sources cs
                    JOIN lead_list_memberships lm
                      ON lm.workspace_id = cs.workspace_id
                     AND lm.list_id = cs.list_id AND lm.lead_id = p.lead_id
                    JOIN lead_lists ll
                      ON ll.workspace_id = cs.workspace_id AND ll.id = cs.list_id
                    WHERE cs.workspace_id = :ws AND cs.audience_id = p.audience_id
                   ) AS source,
                   rm.actor_id AS removed_by,
                   CASE WHEN p.status IN ('REMOVED', 'DELETED')
                        THEN COALESCE(rm.recorded_at, p.erased_at,
                                      p.enrollment_updated_at, p.lead_archived_at)
                   END AS removed_at
            FROM page p
            -- Who removed or deleted the lead. audit_events is readable only
            -- with audit.read (RLS), so for other roles this finds nothing.
            LEFT JOIN LATERAL (
                SELECT ae.actor_id, ae.recorded_at
                FROM audit_events ae
                WHERE ae.workspace_id = :ws
                  AND ((ae.target_type = 'campaign' AND ae.target_id = :cid
                        AND ae.action = 'campaign.leads_removed'
                        AND ae.after_state -> 'lead_ids' ? p.lead_id::text)
                       OR (ae.target_type = 'lead' AND ae.target_id = p.lead_id
                           AND ae.action = 'lead.erase'))
                ORDER BY ae.recorded_at DESC
                LIMIT 1
            ) rm ON p.status IN ('REMOVED', 'DELETED')
            ORDER BY {order.replace("r.", "p.")}
            """  # noqa: S608 -- only whitelisted fragments are interpolated
        )
        sources_sql = text(
            cte
            + """
            SELECT DISTINCT ll.id, ll.name
            FROM audience_capture_sources cs
            JOIN auds ON auds.id = cs.audience_id
            JOIN lead_lists ll
              ON ll.workspace_id = cs.workspace_id AND ll.id = cs.list_id
            WHERE cs.workspace_id = :ws
            ORDER BY ll.name
            """
        )

        # Imported here: empty_variables reads this module's row query.
        from app.modules.campaigns.empty_variables import empty_variable_issues

        def campaign_and_columns() -> tuple[Any, list[SheetColumn]]:
            row = self._campaign(context, campaign_id)
            return row, self._sequence_columns(context.workspace_id, row)

        (campaign, columns), by_status, page, sources, empty = read_together(
            self.session,
            campaign_and_columns,
            lambda: self.session.execute(counts_sql, base_params).mappings().all(),
            lambda: self.session.execute(text(page_sql), params).mappings().all(),
            lambda: self.session.execute(sources_sql, base_params).mappings().all(),
            lambda: empty_variable_issues(
                self.session, context.workspace_id, campaign_id
            ),
        )
        counts = SheetCounts()
        for row in by_status:
            setattr(counts, row["status"].lower(), int(row["n"]))
            counts.total += int(row["n"])

        editable = campaign["status"] in EDITABLE_STATUSES and has_permission(
            context.role_code, "contacts.manage"
        )
        live = campaign["activation_id"] is not None and campaign["status"] in (
            "RUNNING",
            "PAUSED",
            "SCHEDULED",
        )
        may_execute = has_permission(context.role_code, "campaigns.execute")
        return CampaignLeadsSheetOut(
            campaign_status=campaign["status"],
            editable=editable,
            read_only_reason=(
                None
                if editable
                else NOT_EDITABLE_MESSAGE
                if campaign["status"] not in EDITABLE_STATUSES
                else "You don't have permission to edit leads"
            ),
            can_remove=live and may_execute,
            can_refresh=live
            and may_execute
            and campaign["campaign_type"] == CAMPAIGN_TYPE_STANDARD,
            empty_variables=empty,
            columns=columns,
            sources=[SheetSource(id=s["id"], name=s["name"]) for s in sources],
            counts=counts,
            total=int(page[0]["full_count"]) if page else 0,
            limit=limit,
            offset=offset,
            rows=[_row(r, columns) for r in page],
        )

    # ------------------------------------------------------------------ edit

    def update_lead(
        self,
        context: WorkspaceContext,
        campaign_id: UUID,
        lead_id: UUID,
        payload: CampaignLeadUpdateIn,
    ) -> LeadOut:
        campaign = self._campaign(context, campaign_id)
        if campaign["status"] not in EDITABLE_STATUSES:
            raise AppError(
                "campaign_not_editable", NOT_EDITABLE_MESSAGE, status_code=409
            )
        in_campaign = self.session.execute(
            text(
                "SELECT 1 FROM campaign_audience_members"
                " WHERE workspace_id = :ws AND campaign_id = :cid AND lead_id = :lead"
                " LIMIT 1"
            ),
            {
                "ws": str(context.workspace_id),
                "cid": str(campaign_id),
                "lead": str(lead_id),
            },
        ).first()
        if in_campaign is None:
            raise AppError("not_found", "Lead is not in this campaign", status_code=404)
        # shortcut: no lock against a resume committing between this check and
        # the update; that edit still reaches follow-ups planned later. Lock the
        # campaign row if this ever matters.
        return LeadService(self.session).update_lead(context, lead_id, payload)

    # --------------------------------------------------------------- refresh

    def refresh_lead_data(
        self, context: WorkspaceContext, campaign_id: UUID
    ) -> CampaignLeadsRefreshOut:
        """Queue "Refresh lead data" (I-118): the worker brings the emails that are
        not sent yet up to date with the leads. Safe to repeat."""
        campaign = self._campaign(context, campaign_id)
        if campaign["activation_id"] is None or campaign["status"] not in (
            "RUNNING",
            "PAUSED",
            "SCHEDULED",
        ):
            raise AppError(
                "campaign_not_active",
                "Lead data can be refreshed only in a launched, unfinished campaign.",
                status_code=409,
            )
        if campaign["campaign_type"] != CAMPAIGN_TYPE_STANDARD:
            raise AppError(
                "campaign_type_unsupported",
                "Personalized campaigns keep the lead data they were launched with.",
                status_code=409,
            )
        record_user_audit(
            self.session,
            context,
            action="campaign.lead_data_refresh_requested",
            target_type="campaign",
            target_id=campaign_id,
        )
        self.session.commit()
        from app.services.task_dispatch import get_task_producer

        get_task_producer().send_task(
            "campaigns.refresh_lead_data",
            kwargs={
                "workspace_id": str(context.workspace_id),
                "campaign_id": str(campaign_id),
                "trigger": "manual",
            },
            queue="campaigns",
        )
        return CampaignLeadsRefreshOut()

    # ---------------------------------------------------------------- remove

    def remove_leads(
        self,
        context: WorkspaceContext,
        campaign_id: UUID,
        payload: CampaignLeadsRemoveIn,
    ) -> CampaignLeadsRemoveOut:
        campaign = self._campaign(context, campaign_id)
        if campaign["activation_id"] is None or campaign["status"] not in (
            "RUNNING",
            "PAUSED",
            "SCHEDULED",
        ):
            raise AppError(
                "campaign_not_active",
                "Leads can be removed only from a launched, unfinished campaign.",
                status_code=409,
            )
        unfinished = self.session.execute(
            text(
                "SELECT 1 FROM campaign_planning_jobs"
                " WHERE workspace_id = :ws AND campaign_id = :cid"
                " AND activation_id = :act AND state <> 'READY' LIMIT 1"
            ),
            {
                "ws": str(context.workspace_id),
                "cid": str(campaign_id),
                "act": str(campaign["activation_id"]),
            },
        ).first()
        if unfinished is not None:
            raise AppError(
                "planning_unfinished",
                "Wait until lead preparation has finished, then remove leads.",
                status_code=409,
            )
        requested = sorted({str(i) for i in payload.lead_ids})
        enrolled = [
            str(r)
            for r in self.session.execute(
                text(
                    "SELECT lead_id FROM campaign_enrollments"
                    " WHERE workspace_id = :ws AND campaign_id = :cid"
                    " AND lead_id = ANY(CAST(:ids AS uuid[])) AND state = 'ACTIVE'"
                ),
                {
                    "ws": str(context.workspace_id),
                    "cid": str(campaign_id),
                    "ids": requested,
                },
            ).scalars()
        ]
        if enrolled:
            record_user_audit(
                self.session,
                context,
                action="campaign.leads_removed",
                target_type="campaign",
                target_id=campaign_id,
                after_state={"lead_ids": enrolled},
            )
        self.session.commit()
        if enrolled:
            from app.services.task_dispatch import get_task_producer

            get_task_producer().send_task(
                "campaigns.remove_leads",
                kwargs={
                    "workspace_id": str(context.workspace_id),
                    "campaign_id": str(campaign_id),
                    "lead_ids": enrolled,
                },
                queue="campaigns",
            )
        return CampaignLeadsRemoveOut(
            requested=len(requested),
            removing=len(enrolled),
            skipped=len(requested) - len(enrolled),
        )

    # --------------------------------------------------------------- helpers

    def _campaign(self, context: WorkspaceContext, campaign_id: UUID) -> Any:
        row = (
            self.session.execute(
                text(
                    "SELECT id, status, activation_id, campaign_type,"
                    " COALESCE(activated_sequence_id, draft_sequence_id) AS sequence_id"
                    " FROM campaigns WHERE workspace_id = :ws AND id = :cid"
                ),
                {"ws": str(context.workspace_id), "cid": str(campaign_id)},
            )
            .mappings()
            .first()
        )
        if row is None:
            raise AppError("not_found", "Campaign not found", status_code=404)
        return row

    def _sequence_columns(self, workspace_id: UUID, campaign: Any) -> list[SheetColumn]:
        """Lead fields the sequence's emails use beyond the fixed columns."""
        if campaign["sequence_id"] is None:
            return []
        steps = self.session.execute(
            text(
                "SELECT email_subject, email_body_html, email_preheader"
                " FROM sequence_steps"
                " WHERE workspace_id = :ws AND sequence_id = :sid AND kind = 'EMAIL'"
            ),
            {"ws": str(workspace_id), "sid": str(campaign["sequence_id"])},
        ).mappings()
        standard: set[str] = set()
        custom: set[str] = set()
        for step in steps:
            for part in ("email_subject", "email_body_html", "email_preheader"):
                try:
                    _, found = parse_and_validate_variables(step[part] or "", part)
                except AppError:
                    continue  # an invalid draft step: nothing to add
                standard.update(found["standard"])
                custom.update(found["custom"])
        names = sorted({VARIABLE_ALIASES.get(n, n) for n in standard} - set(_FIXED))
        return [
            SheetColumn(key=n, label=n.replace("_", " ").capitalize()) for n in names
        ] + [SheetColumn(key=f"custom.{n}", label=n) for n in sorted(custom)]


def _row(r: Any, columns: list[SheetColumn]) -> SheetRow:
    custom = r["custom_fields"] if isinstance(r["custom_fields"], dict) else {}
    values: dict[str, Any] = {}
    for column in columns:
        if column.key.startswith("custom."):
            values[column.key] = custom.get(column.key[len("custom.") :])
        else:
            values[column.key] = r.get(column.key)
    return SheetRow(
        lead_id=r["lead_id"],
        lead_version=int(r["lead_version"]),
        email=r["email"],
        first_name=r["first_name"],
        last_name=r["last_name"],
        company=r["company"],
        phone=r["phone"],
        values=values,
        custom_fields=custom,
        status=r["status"],
        exclusion_reason=r["exclusion_reason"],
        source=r["source"],
        added_at=r["added_at"],
        last_activity_at=r["last_activity_at"],
        removed_at=r["removed_at"],
        removed_by=r["removed_by"],
        removal_reason=r["removal_reason"],
        bounce_recipient_unclear=bool(r.get("bounce_recipient_unclear")),
        erased=bool(r["erased"]),
    )
