"""Which variables a campaign's emails use without a fallback, and for how many
leads they are empty (I-118): "152 of 152 leads have no first name"."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.modules.campaigns.leads_sheet import _ROWS_CTE
from app.modules.campaigns.schemas import PreflightIssue, PreflightResult
from app.modules.leads.fields import PROFILE_FIELD_NAMES
from app.modules.personalization.version import CAMPAIGN_TYPE_HYPER
from app.modules.templates.variables import variables_without_fallback

CODE = "variable_empty"
# From this share of leads on, launching or resuming needs the user's confirmation.
_CONFIRM_SHARE = 0.5
_CUSTOM = "custom."
# Column names are interpolated into SQL, so only these ever are.
_COLUMNS = (
    "first_name",
    "last_name",
    "company",
    "title",
    "email",
    *PROFILE_FIELD_NAMES,
)


def empty_variable_issues(
    session: Session, workspace_id: UUID, campaign_id: UUID
) -> list[PreflightIssue]:
    """One warning per variable that is empty for a lead who still gets an email
    using it, most affected first. Read-only."""
    ids = {"ws": str(workspace_id), "cid": str(campaign_id)}
    # A same-thread step is sent with the first email's subject, not its own. to_jsonb,
    # because resuming must also work where 0048 is not applied (no such column).
    steps = (
        session.execute(
            text(
                """
                SELECT s.position, s.email_body_html,
                       CASE WHEN (pg_catalog.to_jsonb(s) ->> 'email_same_thread')
                                 IS DISTINCT FROM 'true'
                            THEN s.email_subject END AS email_subject,
                       s.email_preheader, c.campaign_type
                FROM campaigns c
                JOIN sequence_steps s
                  ON s.workspace_id = c.workspace_id
                 AND s.sequence_id
                     = COALESCE(c.activated_sequence_id, c.draft_sequence_id)
                WHERE c.workspace_id = :ws AND c.id = :cid AND s.kind = 'EMAIL'
                """
            ),
            ids,
        )
        .mappings()
        .all()
    )
    last_use: dict[str, int] = {}  # variable -> position of the last email using it
    for step in steps:
        for name in variables_without_fallback(
            step["email_subject"], step["email_body_html"], step["email_preheader"]
        ):
            if name in _COLUMNS or name.startswith(_CUSTOM):
                last_use[name] = max(last_use.get(name, 0), int(step["position"]))
    if not last_use:
        return []

    # A personalized campaign renders the values captured with its audience.
    hyper = steps[0]["campaign_type"] == CAMPAIGN_TYPE_HYPER
    params: dict[str, Any] = {**ids, "cids": [str(campaign_id)]}
    names = sorted(last_use)
    counts = []
    for i, name in enumerate(names):
        params[f"pos{i}"] = last_use[name]
        if name.startswith(_CUSTOM):
            params[f"key{i}"] = name[len(_CUSTOM) :]
            source = (
                "am.frozen_variables -> 'custom_fields'" if hyper else "r.custom_fields"
            )
            value = f"{source} ->> CAST(:key{i} AS text)"
        else:
            value = f"am.frozen_variables ->> '{name}'" if hyper else f"r.{name}::text"
        pending = f"COALESCE(e.next_sequence_position, 1) <= :pos{i}"
        counts.append(
            f"count(*) FILTER (WHERE {pending}) AS total{i},"
            f" count(*) FILTER (WHERE {pending}"
            f" AND COALESCE({value}, '') !~ '\\S') AS empty{i}"
        )
    cte = _ROWS_CTE.format(
        profile_columns=", ".join(f"l.{n}" for n in PROFILE_FIELD_NAMES)
    )
    row = (
        session.execute(
            text(
                cte
                + f"""
                SELECT {", ".join(counts)}
                FROM ranked r
                JOIN campaign_audience_members am
                  ON am.workspace_id = :ws AND am.id = r.member_id
                LEFT JOIN campaign_enrollments e
                  ON e.workspace_id = :ws AND e.campaign_id = r.campaign_id
                 AND e.audience_member_id = r.member_id
                WHERE r.status IN ('WILL_SEND', 'SENT')
                  AND r.lead_archived_at IS NULL
                  AND COALESCE(e.state, 'ACTIVE') = 'ACTIVE'
                """  # noqa: S608 -- only whitelisted column names are interpolated
            ),
            params,
        )
        .mappings()
        .one()
    )
    found = [
        (int(row[f"empty{i}"]), int(row[f"total{i}"]), name)
        for i, name in enumerate(names)
        if row[f"empty{i}"]
    ]
    return [
        _issue(name, empty, total)
        for empty, total, name in sorted(found, key=lambda f: (-f[0], f[2]))
    ]


def _issue(name: str, empty: int, total: int) -> PreflightIssue:
    label = (
        f'custom field "{name[len(_CUSTOM) :]}"'
        if name.startswith(_CUSTOM)
        else name.replace("_", " ")
    )
    return PreflightIssue(
        code=CODE,
        message=(
            f"{empty} of {total} leads {'has' if empty == 1 else 'have'} no {label}. "
            f"{{{{{name}}}}} will be blank in their emails. Add the missing values, "
            "or write a fallback such as {{first_name|there}}."
        ),
        field_path="audience",
        requires_confirmation=empty >= total * _CONFIRM_SHARE,
    )


def require_confirmation(preflight: PreflightResult, confirmed: bool) -> None:
    """Refuse to launch or resume while a variable is empty for half of the leads or
    more, unless the user confirmed it."""
    blocking = [w for w in preflight.warnings if w.requires_confirmation]
    if blocking and not confirmed:
        raise AppError(
            "empty_variables_unconfirmed",
            " ".join(w.message for w in blocking),
            status_code=409,
            details=preflight.model_dump(mode="json"),
        )
