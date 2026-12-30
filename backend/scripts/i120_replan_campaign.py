# ruff: noqa: E501
"""I-120 one-off: plan a running campaign's waiting emails again, now, with its
current daily limit, sending window, days and timezone.

It does what "Pause" and "Resume" do since I-120, without stopping the campaign: the
schedule generation goes up by one and the same reconcile pass gives every email that
is not sent, claimed or attempted a new time from now. Emails already attempted keep
their time. The mailbox limits, the spacing, the emails sent in the last day (of every
campaign on the mailbox) and the follow-up waits are respected. Like a resume, the pass
also brings the emails up to date with the leads and steps. It writes a
'campaign.schedule_replanned' audit event.

Everything happens in one transaction. --dry-run (the default) rolls it back, so the
plan it prints is real and nothing changes; meanwhile the campaign's waiting emails are
locked for a few seconds. --apply commits; repeating it is safe. The worker image must
already contain the I-120 code. Only an ACTIVE OWNER or MANAGER may change a running
campaign in the database, so the generation is raised as one of them.

Run inside a worker container:
  python /tmp/i120.py <campaign_id>            # dry run
  python /tmp/i120.py <campaign_id> --apply
  python /tmp/i120.py --all-running            # dry run, one line per campaign
  python /tmp/i120.py --all-running --apply

--all-running takes every RUNNING campaign of every workspace, oldest first, each in
its own transaction: an error in one is reported at the end (exit code 1) and the others
still go on. Personalized campaigns are skipped.
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.orm import Session

BATCH_SIZE = 500


@dataclass
class Report:
    name: str
    settings: str
    timezone: ZoneInfo
    before: dict[date, int] = field(default_factory=dict)
    after: dict[date, int] = field(default_factory=dict)
    next_before: datetime | None = None
    next_after: datetime | None = None
    finish_before: datetime | None = None
    finish_after: datetime | None = None
    emails_rerendered: int = 0
    skipped: dict[str, int] = field(default_factory=dict)

    def show(self, at: datetime | None) -> str:
        return f"{at.astimezone(self.timezone):%d %b %Y %H:%M}" if at else "-"


def run(session_factory: Callable[[], Session], campaign_id: UUID, *, apply: bool) -> Report:
    from app.core.config import Settings
    from app.db.context import set_transaction_context
    from app.modules.campaigns.pacing import MailboxPacing
    from app.modules.campaigns.reconcile import ReconcileService
    from app.modules.campaigns.worker_repository import CampaignWorkerRepository
    from app.modules.sending.repository import _safe_set_role, _safe_set_workspace

    if not hasattr(CampaignWorkerRepository, "record_schedule_replanned"):
        raise SystemExit("this image does not contain the I-120 code: rebuild the worker first")
    ids: dict[str, Any] = {"cid": str(campaign_id)}
    with session_factory() as session:
        # app_scheduler's campaigns policy is not workspace-scoped (0011).
        _safe_set_role(session, "app_scheduler")
        _safe_set_workspace(session, None)
        workspace = session.execute(
            text("SELECT workspace_id FROM public.campaigns WHERE id = :cid"), ids
        ).scalar()
        session.rollback()
        if workspace is None:
            raise SystemExit(f"campaign {campaign_id} not found")
        ws = UUID(str(workspace))
        ids["ws"] = str(ws)

        _safe_set_role(session, "app_worker_general")
        set_transaction_context(session, workspace_id=ws)
        campaign = (
            session.execute(
                text(
                    """
                    SELECT c.name, c.status, c.campaign_type, c.planning_status, s.revision,
                           s.timezone, s.window_start_local, s.window_end_local, s.daily_limit,
                           (SELECT w.user_id FROM public.workspace_memberships w
                             WHERE w.workspace_id = c.workspace_id AND w.status = 'ACTIVE'
                               AND w.role_code IN ('OWNER', 'MANAGER')
                             ORDER BY w.role_code DESC, w.user_id LIMIT 1) AS acting_user
                    FROM public.campaigns c
                    JOIN public.campaign_settings_versions s
                      ON s.workspace_id = c.workspace_id AND s.id = c.current_settings_id
                    WHERE c.workspace_id = :ws AND c.id = :cid
                    """
                ),
                ids,
            )
            .mappings()
            .one()
        )
        if (campaign["status"], campaign["campaign_type"], campaign["planning_status"]) != ("RUNNING", "STANDARD", "READY"):
            raise SystemExit(
                f"campaign {campaign['name']!r} is {campaign['status']} / {campaign['campaign_type']} / planning "
                f"{campaign['planning_status']}: only a running standard campaign can be planned again here "
                "(a paused one is planned again when it is resumed)"
            )
        report = Report(
            name=campaign["name"],
            settings=f"revision {campaign['revision']}, {campaign['daily_limit'] or 'no'} per day limit, "
            f"{campaign['window_start_local']:%H:%M}-{campaign['window_end_local']:%H:%M} {campaign['timezone']}",
            timezone=ZoneInfo(campaign["timezone"]),
        )

        def plan() -> list[datetime]:
            _safe_set_role(session, "app_worker_general")
            return list(
                session.execute(
                    text(
                        "SELECT due_at FROM public.messages WHERE workspace_id = :ws AND campaign_id = :cid "
                        "AND status IN ('SCHEDULED', 'RETRY_SCHEDULED') ORDER BY due_at"
                    ),
                    ids,
                ).scalars()
            )

        def days(times: list[datetime]) -> dict[date, int]:
            return dict(sorted(Counter(t.astimezone(report.timezone).date() for t in times).items()))

        old = plan()
        report.before = days(old)
        report.next_before, report.finish_before = (old[0], old[-1]) if old else (None, None)

        set_transaction_context(session, user_id=campaign["acting_user"], workspace_id=ws)
        session.execute(text("RESET ROLE; SET LOCAL ROLE app_api"))
        generation = session.execute(
            text(
                "UPDATE public.campaigns SET schedule_generation = schedule_generation + 1 "
                "WHERE workspace_id = :ws AND id = :cid AND status = 'RUNNING' RETURNING schedule_generation"
            ),
            ids,
        ).scalar()
        if generation is None:
            raise SystemExit("the campaign could not be updated (paused meanwhile, or no active owner or manager)")

        settings = Settings.current()
        service = ReconcileService(
            CampaignWorkerRepository(session),
            default_pacing=MailboxPacing(
                daily_cap=settings.mailbox_default_daily_cap,
                min_spacing_seconds=settings.mailbox_default_min_spacing_seconds,
            ),
        )
        after_due_at: datetime | None = None
        after_id: UUID | None = None
        while True:
            batch = service.reconcile_batch(
                workspace_id=ws,
                campaign_id=campaign_id,
                generation=int(generation),
                limit=BATCH_SIZE,
                after_due_at=after_due_at,
                after_id=after_id,
            )
            report.emails_rerendered += batch.rerendered
            for reason, count in batch.reasons.items():
                report.skipped[reason] = report.skipped.get(reason, 0) + count
            if batch.fetched < BATCH_SIZE:
                break
            after_due_at, after_id = batch.last_due_at, batch.last_id

        new = plan()
        report.after = days(new)
        report.next_after, report.finish_after = (new[0], new[-1]) if new else (None, None)
        if apply:
            session.commit()
        else:
            session.rollback()
        return report


def _per_day(days: dict[date, int]) -> int:
    return max(days.values(), default=0)


def run_all(session_factory: Callable[[], Session], *, apply: bool) -> int:
    """Every RUNNING campaign, one transaction each. Returns how many failed."""
    from app.modules.personalization.version import CAMPAIGN_TYPE_HYPER
    from app.modules.sending.repository import _safe_set_role, _safe_set_workspace

    with session_factory() as session:
        _safe_set_role(session, "app_scheduler")
        _safe_set_workspace(session, None)
        campaigns = session.execute(
            text(
                "SELECT id, name, campaign_type FROM public.campaigns "
                "WHERE status = 'RUNNING' ORDER BY created_at, id"
            )
        ).all()
        session.rollback()

    print("per day = emails on the busiest day; times are in each campaign's timezone\n")
    print(f"{'campaign':<38}{'waiting':>8}  {'per day':<14}{'last email':<42}name")
    done = skipped = waiting = 0
    before: Counter[date] = Counter()
    after: Counter[date] = Counter()
    failed: list[tuple[UUID, str, str]] = []
    for campaign_id, name, campaign_type in campaigns:
        if campaign_type == CAMPAIGN_TYPE_HYPER:
            skipped += 1
            print(f"{campaign_id!s:<38}skipped: personalized campaigns are not planned again  {name}", flush=True)
            continue
        try:
            report = run(session_factory, campaign_id, apply=apply)
        except (Exception, SystemExit) as exc:  # run() refuses with SystemExit
            # The first line only: a database error goes on with the row's values.
            reason = (str(exc).splitlines() or [""])[0]
            failed.append((campaign_id, name, f"{type(exc).__name__}: {reason}"))
            print(f"{campaign_id!s:<38}FAILED, see below  {name}", flush=True)
            continue
        done += 1
        waiting += sum(report.after.values())
        before.update(report.before)
        after.update(report.after)
        per_day = f"{_per_day(report.before)} -> {_per_day(report.after)}"
        last = f"{report.show(report.finish_before)} -> {report.show(report.finish_after)}"
        print(f"{campaign_id!s:<38}{sum(report.after.values()):>8}  {per_day:<14}{last:<42}{name}", flush=True)

    print(
        f"\ntotal: {len(campaigns)} running, {done} {'planned again' if apply else 'would be planned again'}, "
        f"{skipped} skipped, {len(failed)} failed; {waiting} emails waiting, "
        f"busiest day {_per_day(before)} -> {_per_day(after)}, "
        f"last day {max(before, default='-')} -> {max(after, default='-')}"
    )
    for campaign_id, name, reason in failed:
        print(f"FAILED {campaign_id} {name!r}: {reason}")
    if not apply:
        print(
            "\nEach campaign was tried on its own. With --apply, campaigns that share a mailbox also make "
            "room for the ones planned before them, so their times can be later than shown here."
        )
    print(f"\n{'APPLIED' if apply else 'DRY RUN (nothing changed)'}")
    return len(failed)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("campaign_id", type=UUID, nargs="?")
    target.add_argument("--all-running", action="store_true", help="every RUNNING campaign of every workspace")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", default=True)
    mode.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)

    from app.core.config import Settings
    from app.db.session import make_session_factory

    session_factory = make_session_factory(Settings.current())
    if args.all_running:
        return 1 if run_all(session_factory, apply=args.apply) else 0
    report = run(session_factory, args.campaign_id, apply=args.apply)

    print(f"campaign={args.campaign_id} name={report.name!r}\nsettings: {report.settings}\n")
    print(f"{'day':<12}{'before':>8}{'after':>8}")
    for day in sorted({*report.before, *report.after}):
        print(f"{day:%d %b %Y} {report.before.get(day, 0):>8}{report.after.get(day, 0):>8}")
    print(f"{'waiting':<12}{sum(report.before.values()):>8}{sum(report.after.values()):>8}\n")
    print(f"next email:  {report.show(report.next_before)}  ->  {report.show(report.next_after)}")
    print(f"last email:  {report.show(report.finish_before)}  ->  {report.show(report.finish_after)}")
    if report.emails_rerendered:
        print(f"emails also brought up to date with their lead or step: {report.emails_rerendered}")
    if report.skipped:
        print(f"left for the scheduler's repair pass: {report.skipped}")
    print(f"\n{'APPLIED' if args.apply else 'DRY RUN (nothing changed)'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
