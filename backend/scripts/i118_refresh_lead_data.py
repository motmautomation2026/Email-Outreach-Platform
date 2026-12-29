# ruff: noqa: E501
"""I-118 one-off: bring one campaign's unsent emails up to date with its leads.

For a STANDARD campaign that is scheduled, running or paused, the values captured for
each ACTIVE lead are replaced by the lead's current ones, and every email that is not
sent or claimed yet is rendered again. Sent and claimed emails, send times, erased
leads and the campaign's status do not change. It is the same code as "Refresh lead
data" on the campaign, and writes the same audit event.

--dry-run (the default) does all the work in one transaction and rolls it back, so the
counts are real and nothing changes; while it runs, the campaign's unsent emails are
locked and wait. --apply commits batch by batch; repeating it is safe.
It needs migrations 0056 and 0062.

Run inside a worker container, after re-importing the names:
  python /tmp/i118_refresh.py <campaign_id>            # dry run
  python /tmp/i118_refresh.py <campaign_id> --apply
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session

BATCH_SIZE = 500


@dataclass
class Report:
    name: str
    status: str
    leads: int = 0
    leads_refreshed: int = 0
    emails_updated: int = 0
    issues: list[Any] = field(default_factory=list)


def run(session_factory: Callable[[], Session], campaign_id: UUID, *, apply: bool) -> Report:
    from app.db.context import set_transaction_context
    from app.modules.campaigns.empty_variables import empty_variable_issues
    from app.modules.campaigns.lead_refresh import LeadRefreshService
    from app.modules.campaigns.worker_repository import CampaignWorkerRepository
    from app.modules.personalization.version import CAMPAIGN_TYPE_STANDARD
    from app.modules.sending.repository import _safe_set_role, _safe_set_workspace

    with session_factory() as session:
        # app_scheduler's campaigns policy is not workspace-scoped (0011).
        _safe_set_role(session, "app_scheduler")
        _safe_set_workspace(session, None)
        workspace = session.execute(
            text("SELECT workspace_id FROM public.campaigns WHERE id = :id"),
            {"id": str(campaign_id)},
        ).scalar()
        session.rollback()
        if workspace is None:
            raise SystemExit(f"campaign {campaign_id} not found")
        ws = UUID(str(workspace))
        repo = CampaignWorkerRepository(session)
        _safe_set_role(session, "app_worker_general")
        set_transaction_context(session, workspace_id=ws)
        name, status = session.execute(
            text("SELECT name, status FROM public.campaigns WHERE workspace_id = :ws AND id = :id"),
            {"ws": str(ws), "id": str(campaign_id)},
        ).one()
        if repo.lead_refresh_type(workspace_id=ws, campaign_id=campaign_id) != CAMPAIGN_TYPE_STANDARD:
            raise SystemExit(
                f"campaign {name!r} is {status}: only a scheduled, running or paused standard campaign can be refreshed"
            )
        if not repo.lead_refresh_guard_ready():
            raise SystemExit("apply migration 0062_lead_data_refresh.sql first")

        report = Report(name=name, status=status)
        after: UUID | None = None
        while True:
            batch = LeadRefreshService(repo).refresh_batch(
                workspace_id=ws, campaign_id=campaign_id, limit=BATCH_SIZE, after_id=after
            )
            report.leads += batch.fetched
            report.leads_refreshed += batch.leads_refreshed
            report.emails_updated += batch.emails_updated
            finished = batch.fetched < BATCH_SIZE
            if finished:
                if report.leads_refreshed or report.emails_updated:
                    repo.record_lead_refresh(
                        workspace_id=ws,
                        campaign_id=campaign_id,
                        trigger="i118_script",
                        leads_refreshed=report.leads_refreshed,
                        emails_updated=report.emails_updated,
                    )
                report.issues = empty_variable_issues(session, ws, campaign_id)
            if apply:
                session.commit()
                _safe_set_role(session, "app_worker_general")
                set_transaction_context(session, workspace_id=ws)
            if finished:
                session.rollback()
                return report
            after = batch.last_id


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("campaign_id", type=UUID)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", default=True)
    mode.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)

    from app.core.config import Settings
    from app.db.session import make_session_factory

    report = run(make_session_factory(Settings.current()), args.campaign_id, apply=args.apply)
    print(f"campaign={args.campaign_id} name={report.name!r} status={report.status}")
    for issue in report.issues:
        print(f"STILL EMPTY: {issue.message}")
    print(
        f"\n{'APPLIED' if args.apply else 'DRY RUN (nothing changed)'}: "
        f"active_leads={report.leads} leads_refreshed={report.leads_refreshed} "
        f"emails_updated={report.emails_updated}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
