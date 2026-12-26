# ruff: noqa: E501
"""I-105 clean-up: remove the audit rows the reconciliation loop wrote every tick.

Deletes ONLY audit_events rows with action 'message.reconciliation_unsupported',
except the first one of each message, and only rows older than the start of the run.

Deploy the I-105 scheduler first, or the rows come back.

audit_events is append-only by grants (no runtime role may delete), and row-level
security is forced on it. So this needs the database owner login (`postgres`, the
DATABASE_URL user): it never switches to an app_* role, and it stops with WrongRole
when row security would silently hide the rows from the DELETE.

It walks the table once, a range of pages at a time, and commits after each range:
the locks are on the deleted rows only, sending and auditing continue, and an
interrupted run is simply started again. The clean-up itself is recorded in
platform_audit_events ('audit_events.cleanup').

--dry-run (the default) only counts. Run inside a worker container:
  python /tmp/i105_audit_cleanup.py            # dry run
  python /tmp/i105_audit_cleanup.py --apply

Afterwards the space is reusable, not returned: see "Clean up a flooded audit table"
in docs/operations/DEPLOYMENT.md for VACUUM.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import dataclass
from typing import Any

ACTION = "message.reconciliation_unsupported"
# 8 KB pages; about 15,000 of these rows.
PAGES_PER_BATCH = 500

_COUNT = (
    "SELECT count(*) FROM public.audit_events WHERE action = %s AND recorded_at < %s"
)


class WrongRole(RuntimeError):
    pass


@dataclass
class Report:
    before: int
    kept: int
    deleted: int = 0
    after: int = 0
    batches: int = 0


def _one(conn: Any, sql: str, params: list[Any] | None = None) -> Any:
    return conn.execute(sql, params).fetchone()[0]


def _check_role(conn: Any) -> None:
    ok = _one(
        conn,
        "SELECT (r.rolsuper OR r.rolbypassrls) "
        "AND has_table_privilege('public.audit_events', 'DELETE') "
        "AND has_table_privilege('public.platform_audit_events', 'INSERT') "
        "FROM pg_catalog.pg_roles r WHERE r.rolname = current_user",
    )
    if not ok:
        raise WrongRole(
            "connect as the database owner (postgres): this login cannot delete "
            "audit rows, or row-level security would hide them"
        )


def run(
    conn: Any,
    *,
    apply: bool,
    pages_per_batch: int = PAGES_PER_BATCH,
    pause_seconds: float = 0.2,
) -> Report:
    """`conn` is a psycopg connection in autocommit mode: each statement commits."""
    _check_role(conn)
    cutoff = _one(conn, "SELECT now()")
    keep = [
        row[0]
        for row in conn.execute(
            "SELECT DISTINCT ON (workspace_id, target_id) id FROM public.audit_events "
            "WHERE action = %s AND recorded_at < %s "
            "ORDER BY workspace_id, target_id, recorded_at, id",
            [ACTION, cutoff],
        ).fetchall()
    ]
    before = _one(conn, _COUNT, [ACTION, cutoff])
    report = Report(before=before, kept=len(keep), after=before)
    if not apply or before == len(keep):
        return report

    pages = _one(
        conn,
        "SELECT pg_relation_size('public.audit_events') / current_setting('block_size')::int",
    )
    for first in range(0, pages, pages_per_batch):
        report.deleted += conn.execute(
            "DELETE FROM public.audit_events "
            "WHERE ctid >= %s::tid AND ctid < %s::tid "
            "AND action = %s AND recorded_at < %s AND id <> ALL(%s::uuid[])",
            [f"({first},0)", f"({first + pages_per_batch},0)", ACTION, cutoff, keep],
        ).rowcount
        report.batches += 1
        time.sleep(pause_seconds)
    report.after = _one(conn, _COUNT, [ACTION, cutoff])
    conn.execute(
        "INSERT INTO public.platform_audit_events "
        "(actor_kind, action, target_type, before_state, after_state, reason) "
        "VALUES ('SYSTEM', 'audit_events.cleanup', 'audit_events', %s::jsonb, %s::jsonb, %s)",
        [
            json.dumps({"action": ACTION, "rows": before}),
            json.dumps({"rows": report.after, "deleted": report.deleted}),
            "I-105: duplicate no-op audit rows; the first per message is kept",
        ],
    )
    return report


def _print_sizes(conn: Any, title: str) -> None:
    rows, size = conn.execute(
        "SELECT (SELECT count(*) FROM public.audit_events), "
        "pg_size_pretty(pg_total_relation_size('public.audit_events'))"
    ).fetchone()
    print(f"{title}: audit_events rows={rows} size={size}")
    for action, count in conn.execute(
        "SELECT action, count(*) FROM public.audit_events GROUP BY 1 ORDER BY 2 DESC LIMIT 8"
    ).fetchall():
        print(f"  {count:>9}  {action}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", default=True)
    mode.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)

    import psycopg

    from app.core.config import Settings

    url = Settings.current().database_url.replace(
        "postgresql+psycopg://", "postgresql://", 1
    )
    with psycopg.connect(url, autocommit=True) as conn:
        _print_sizes(conn, "BEFORE")
        try:
            report = run(conn, apply=args.apply)
        except WrongRole as exc:
            print(f"REFUSED: {exc}")
            return 1
        if args.apply:
            _print_sizes(conn, "AFTER")
    print(
        f"\n{'APPLIED' if args.apply else 'DRY RUN (nothing changed)'}: action={ACTION} "
        f"before={report.before} keep={report.kept} to_delete={report.before - report.kept} "
        f"deleted={report.deleted} after={report.after} batches={report.batches}"
    )
    if args.apply and report.after != report.kept:
        print("INCOMPLETE: rows remain; run it again")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
