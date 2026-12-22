# ruff: noqa: E501
"""I-92 repair: cancel and redact campaign copies of leads that are already erased.

Before the I-92 fix, planning could enroll an erased lead again from a captured
audience (e.g. "Retry preparation" after a bulk delete), leaving ACTIVE enrollments
and PLANNED/SCHEDULED messages that carry the erased person's destination.

It finds, in every workspace, enrollments of erased leads (leads.erased_at set) that
still need erasure: ACTIVE, an unsent (PLANNED/SCHEDULED) or in-flight message, or a
destination / merge values / rendered content that is not redacted. For each such
lead it re-runs the approved erasure command, public.app_erase_lead, which is
idempotent: unsent messages -> SKIPPED (terminal_reason 'erased'), ACTIVE enrollments
-> STOPPED (ERASED), destination and merge values replaced, rendered content
redacted, in every campaign. It refuses a lead with a send in flight (queued,
sending, retrying, unknown outcome); that lead is reported and left alone.

The command runs as app_api with an ACTIVE OWNER of the workspace in context (the
command requires workspace.manage), and records a 'lead.erase' audit event with that
owner as actor. The owner used is printed per workspace.

--dry-run (the default) runs every command and rolls back, so the counts and any
refusals are real but nothing changes. --apply commits, one transaction per workspace.

Run inside a worker container:
  python /tmp/i92_repair.py            # dry run
  python /tmp/i92_repair.py --apply
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

_FIND = """
    SELECT e.campaign_id, c.name AS campaign_name, e.lead_id,
           e.state = 'ACTIVE' AS active,
           (SELECT count(*) FROM public.messages m
             WHERE m.workspace_id = e.workspace_id AND m.enrollment_id = e.id
               AND m.status IN ('PLANNED', 'SCHEDULED')) AS unsent,
           (SELECT count(*) FROM public.messages m
             WHERE m.workspace_id = e.workspace_id AND m.enrollment_id = e.id
               AND m.status IN ('QUEUED', 'SENDING', 'RETRY_SCHEDULED', 'UNKNOWN_OUTCOME')) AS in_flight,
           (e.frozen_destination NOT LIKE 'erased-%@erased.invalid'
            OR e.frozen_variables <> '{}'::jsonb
            OR EXISTS (
                SELECT 1 FROM public.messages m
                 WHERE m.workspace_id = e.workspace_id AND m.enrollment_id = e.id
                   AND m.rendered_at IS NOT NULL
                   AND (m.content_subject IS DISTINCT FROM '[erased]'
                        OR m.frozen_destination NOT LIKE 'erased-%@erased.invalid'))
           ) AS unredacted
    FROM public.campaign_enrollments e
    JOIN public.leads l ON l.workspace_id = e.workspace_id AND l.id = e.lead_id
    JOIN public.campaigns c ON c.workspace_id = e.workspace_id AND c.id = e.campaign_id
    WHERE e.workspace_id = :ws AND l.erased_at IS NOT NULL
"""


@dataclass
class CampaignCounts:
    name: str
    enrollments: int = 0
    active: int = 0
    unsent: int = 0
    in_flight: int = 0
    unredacted: int = 0


@dataclass
class Report:
    campaigns: dict[UUID, CampaignCounts] = field(default_factory=dict)
    owners: dict[UUID, UUID | None] = field(default_factory=dict)
    erased: list[UUID] = field(default_factory=list)
    refused: dict[UUID, str] = field(default_factory=dict)  # lead -> reason


def _reason(exc: DBAPIError) -> str:
    diag = getattr(getattr(exc, "orig", None), "diag", None)
    primary = getattr(diag, "message_primary", None) or ""
    return primary if primary.startswith("erasure:") else type(exc.orig).__name__


def _repair_workspace(session: Session, ws: UUID, report: Report) -> None:
    from app.db.context import set_transaction_context
    from app.modules.sending.repository import _safe_set_role

    _safe_set_role(session, "app_worker_general")
    set_transaction_context(session, workspace_id=ws)
    rows = [
        r
        for r in session.execute(text(_FIND), {"ws": str(ws)}).mappings()
        if r["active"] or r["unsent"] or r["in_flight"] or r["unredacted"]
    ]
    if not rows:
        return
    for r in rows:
        counts = report.campaigns.setdefault(
            UUID(str(r["campaign_id"])), CampaignCounts(name=r["campaign_name"])
        )
        counts.enrollments += 1
        counts.active += int(r["active"])
        counts.unsent += r["unsent"]
        counts.in_flight += r["in_flight"]
        counts.unredacted += int(r["unredacted"])
    leads = sorted({UUID(str(r["lead_id"])) for r in rows})

    owner = session.execute(
        text(
            "SELECT user_id FROM public.workspace_memberships "
            "WHERE workspace_id = :ws AND role_code = 'OWNER' AND status = 'ACTIVE' "
            "ORDER BY user_id LIMIT 1"
        ),
        {"ws": str(ws)},
    ).scalar()
    report.owners[ws] = owner
    if owner is None:
        report.refused.update(dict.fromkeys(leads, "no_active_owner"))
        return

    _safe_set_role(session, "app_api")
    set_transaction_context(session, user_id=owner, workspace_id=ws)
    for lead in leads:
        try:
            with session.begin_nested():
                session.execute(
                    text("SELECT public.app_erase_lead(:ws, :lead)"),
                    {"ws": str(ws), "lead": str(lead)},
                )
            report.erased.append(lead)
        except DBAPIError as exc:
            report.refused[lead] = _reason(exc)


def run(session_factory: Callable[[], Session], *, apply: bool) -> Report:
    from app.modules.sending.repository import _safe_set_role, _safe_set_workspace

    report = Report()
    with session_factory() as session:
        # Discovery across workspaces as app_scheduler, whose campaigns policy is
        # not workspace-scoped (0011); only activated campaigns have enrollments.
        _safe_set_role(session, "app_scheduler")
        _safe_set_workspace(session, None)
        workspaces = [
            UUID(str(w))
            for w in session.execute(
                text(
                    "SELECT DISTINCT workspace_id FROM public.campaigns "
                    "WHERE activation_id IS NOT NULL ORDER BY 1"
                )
            ).scalars()
        ]
        session.rollback()
        for ws in workspaces:
            try:
                _repair_workspace(session, ws, report)
                if apply:
                    session.commit()
                else:
                    session.rollback()
            except Exception:
                session.rollback()
                raise
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", default=True)
    mode.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)

    from app.core.config import Settings
    from app.db.session import make_session_factory

    report = run(make_session_factory(Settings.current()), apply=args.apply)
    print(
        "campaign_id,campaign_name,enrollments,active,unsent_messages,in_flight_messages,unredacted"
    )
    for cid, c in sorted(report.campaigns.items(), key=lambda kv: kv[1].name):
        print(
            f"{cid},{c.name!r},{c.enrollments},{c.active},{c.unsent},{c.in_flight},{c.unredacted}"
        )
    for ws, owner in report.owners.items():
        print(f"WORKSPACE {ws} acting owner={owner}")
    for lead, reason in sorted(report.refused.items()):
        print(f"REFUSED lead={lead} reason={reason}")
    print(
        f"\n{'APPLIED' if args.apply else 'DRY RUN (nothing changed)'}: "
        f"campaigns={len(report.campaigns)} leads_erased_again={len(report.erased)} "
        f"refused={len(report.refused)}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
