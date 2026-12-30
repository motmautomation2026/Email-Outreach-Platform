"""I-120: a resume plans the waiting emails again with the campaign's current
settings, on a real PostgreSQL as the real roles. No email is sent."""

# ruff: noqa: E402, E501
from __future__ import annotations

import importlib.util
import sys
import uuid
from collections import Counter
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

pytest.importorskip("pgserver")
psycopg = pytest.importorskip("psycopg")

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.modules.campaigns.next_send import campaign_next_send
from app.modules.campaigns.schemas import CampaignSettingsCreateIn
from app.modules.campaigns.settings_service import CampaignSettingsService
from tests.support.pause_support import (
    FakeProducer,
    add_message,
    api,
    audit_count,
    camp,
    msg,
    pause,
    reconcile,
    resume,
    today_at,
    world,
)
from tests.support.real_pg import throwaway_database
from tests.support.real_seed import World, _insert

pytestmark = pytest.mark.filterwarnings("ignore")

IST = ZoneInfo("Asia/Kolkata")
SPACING = timedelta(seconds=60)


@pytest.fixture(scope="module")
def uri():
    with throwaway_database() as value:
        yield value


@pytest.fixture(scope="module")
def session_factory(uri):
    engine = create_engine("postgresql+psycopg://" + uri.split("://", 1)[1], future=True)
    yield sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)
    engine.dispose()


@pytest.fixture()
def su(uri):
    conn = psycopg.connect(uri, autocommit=True)
    yield conn
    conn.close()


@pytest.fixture()
def producer(monkeypatch) -> FakeProducer:
    fake = FakeProducer()
    monkeypatch.setattr("app.services.task_dispatch.get_task_producer", lambda *a, **k: fake)
    monkeypatch.setattr("app.modules.campaigns.preflight.unsubscribe_ready", lambda s: True)
    return fake


def limit(su, w: World, cap: int, spacing: int = 60) -> None:
    _insert(
        su,
        "tenant_rate_policies",
        workspace_id=w.ws,
        mailbox_id=w.mailbox_id,
        kind="MAILBOX",
        unit="MESSAGE",
        window_seconds=86400,
        limit_value=cap,
        min_spacing_seconds=spacing,
    )


def save_settings(session_factory, w: World, **values) -> None:
    payload = {
        "timezone": "UTC",
        "weekdays": [1, 2, 3, 4, 5, 6, 7],
        "window_start_local": time(9, 0),
        "window_end_local": time(17, 0),
        "daily_limit": None,
        **values,
    }
    session, ctx = api(session_factory, w, "MANAGER")
    try:
        CampaignSettingsService(session).create_settings_version(ctx, w.campaign_id, CampaignSettingsCreateIn(**payload))
        session.commit()
    finally:
        session.close()


def edit_and_resume(session_factory, su, w: World, **values) -> int:
    """Pause, save new settings, resume, all through the real services."""
    pause(session_factory, su, w)
    save_settings(session_factory, w, **values)
    resume(session_factory, su, w)
    return int(camp(su, w)["schedule_generation"])


def waiting(su, w: World) -> list[datetime]:
    return [
        row[0]
        for row in su.execute(
            "SELECT due_at FROM public.messages WHERE campaign_id=%s AND status IN ('SCHEDULED','RETRY_SCHEDULED') ORDER BY due_at",
            [w.campaign_id],
        ).fetchall()
    ]


def per_day(times: list[datetime], tz=UTC) -> dict[date, int]:
    return dict(sorted(Counter(t.astimezone(tz).date() for t in times).items()))


def content(su, w: World) -> list[tuple]:
    return su.execute(
        "SELECT id, content_subject, content_body_html, content_digest, rendered_at, anchor_at FROM public.messages WHERE campaign_id=%s ORDER BY id",
        [w.campaign_id],
    ).fetchall()


def share_mailbox(su, first: World, second: World) -> None:
    """Make `second` a campaign of the same workspace that sends from the same mailbox:
    only its messages matter to the planner."""
    su.execute("SET session_replication_role = replica")
    for table in ("messages", "campaigns"):
        column = "campaign_id" if table == "messages" else "id"
        su.execute(f"UPDATE public.{table} SET workspace_id=%s WHERE {column}=%s", [first.ws, second.campaign_id])
    su.execute("UPDATE public.messages SET mailbox_id=%s WHERE campaign_id=%s", [first.mailbox_id, second.campaign_id])
    su.execute("SET session_replication_role = origin")


# --- the reported campaign ----------------------------------------------------


def test_production_case_new_limit_and_window_apply_to_everything_waiting(session_factory, su, producer) -> None:
    w = world(su, members=122)
    limit(su, w, 200)
    now = datetime.now(IST).replace(hour=10, minute=59, second=0, microsecond=0)
    # Revision 1: 40 a day from 12:03, ~17 min apart. 10 went out earlier today.
    for i in range(10):
        at = now - timedelta(minutes=10 * (i + 1))
        add_message(su, w, i, status="SENT", due_at=at, anchor_at=at)
    start = now.replace(hour=12, minute=3)
    for i in range(112):
        add_message(
            su, w, i + 10,
            due_at=start + timedelta(days=i // 40, minutes=(i % 40) * 16.875),
            anchor_at=now - timedelta(days=5),
        )
    before, texts = waiting(su, w), content(su, w)
    assert list(per_day(before, IST).values()) == [40, 40, 32]

    generation = edit_and_resume(
        session_factory, su, w,
        timezone="Asia/Kolkata", window_start_local=time(9, 0), window_end_local=time(23, 23), daily_limit=100,
    )
    reconcile(session_factory, w, generation, now)

    after = waiting(su, w)
    today = now.date()
    assert per_day(after, IST) == {today: 90, today + timedelta(days=1): 22}  # 100 a day, 10 already sent
    assert after[0] < now + timedelta(minutes=1)
    assert time(9, 5) <= after[90].astimezone(IST).time() <= time(9, 45)  # a random day start (I-121)
    assert all(time(9, 0) <= t.astimezone(IST).time() < time(23, 23) for t in after)
    assert all(b - a >= SPACING for a, b in zip(after, after[1:], strict=False))
    assert content(su, w) == texts  # only the times moved


def test_a_smaller_limit_and_fewer_weekdays_push_the_plan_out(session_factory, su, producer) -> None:
    w = world(su, members=6)
    now = today_at(10)
    for i in range(6):
        add_message(su, w, i, due_at=now + timedelta(minutes=10 * i), anchor_at=now - timedelta(days=1))
    tomorrow = now + timedelta(days=1)
    generation = edit_and_resume(session_factory, su, w, daily_limit=2, weekdays=[tomorrow.isoweekday()])

    reconcile(session_factory, w, generation, now)

    assert per_day(waiting(su, w)) == {(tomorrow + timedelta(weeks=k)).date(): 2 for k in range(3)}


# --- what it must respect -----------------------------------------------------


def test_the_mailbox_limit_is_shared_with_other_campaigns(session_factory, su, producer) -> None:
    w, other = world(su, members=6), world(su, members=6)
    limit(su, w, 5)
    now = today_at(10)
    add_message(su, other, 0, status="SENT", due_at=now - timedelta(hours=1), anchor_at=now - timedelta(hours=1))
    theirs = [add_message(su, other, i, due_at=now + timedelta(hours=1, minutes=i)) for i in (1, 2)]
    share_mailbox(su, w, other)
    for i in range(6):
        add_message(su, w, i, due_at=now + timedelta(days=i), anchor_at=now - timedelta(days=1))
    kept = [msg(su, m) for m in theirs]
    generation = edit_and_resume(session_factory, su, w, daily_limit=100)

    reconcile(session_factory, w, generation, now)

    mine = waiting(su, w)
    everything = sorted([*mine, *(m["due_at"] for m in kept), now - timedelta(hours=1)])
    for at in everything:
        assert sum(at - timedelta(days=1) < other_at <= at for other_at in everything) <= 5
    assert per_day(mine)[now.date()] == 2
    assert all(abs(a - b["due_at"]) >= SPACING for a in mine for b in kept)
    assert [msg(su, m) for m in theirs] == kept


def test_a_paused_campaign_does_not_hold_the_mailbox(session_factory, su, producer) -> None:
    w, other = world(su, members=3), world(su, members=5, status="PAUSED")
    limit(su, w, 5)
    now = today_at(10)
    for i in range(5):
        add_message(su, other, i, due_at=now + timedelta(hours=1, minutes=i * 5))
    share_mailbox(su, w, other)
    for i in range(3):
        add_message(su, w, i, due_at=now + timedelta(days=2), anchor_at=now - timedelta(days=1))
    generation = edit_and_resume(session_factory, su, w)

    reconcile(session_factory, w, generation, now)

    assert per_day(waiting(su, w)) == {now.date(): 3}


def test_a_follow_up_never_moves_before_its_wait(session_factory, su, producer) -> None:
    w = world(su, members=2)
    now = today_at(10)
    accepted = now - timedelta(hours=20)  # wait is 48 h
    follow_up = add_message(su, w, 0, step=w.step2, due_at=accepted + timedelta(days=6), anchor_at=accepted)
    first = add_message(su, w, 1, due_at=now + timedelta(days=6), anchor_at=now - timedelta(days=1))
    generation = edit_and_resume(session_factory, su, w, daily_limit=100)

    reconcile(session_factory, w, generation, now)

    assert msg(su, first)["due_at"].date() == now.date()
    earliest = accepted + timedelta(hours=48)
    assert earliest <= msg(su, follow_up)["due_at"] <= earliest + timedelta(days=1)


def test_claimed_and_attempted_messages_are_never_moved(session_factory, su, producer) -> None:
    w = world(su, members=4)
    now = today_at(10)
    held = [
        add_message(su, w, i, status=status, due_at=now + timedelta(minutes=5))
        for i, status in enumerate(("QUEUED", "SENDING", "UNKNOWN_OUTCOME"))
    ]
    retry_at = now + timedelta(hours=5)
    retry = add_message(su, w, 3, status="RETRY_SCHEDULED", due_at=retry_at, next_retry_at=now + timedelta(hours=1))
    su.execute("UPDATE public.messages SET rfc_message_id='<tried@acme.test>' WHERE id=%s", [retry])
    before = [msg(su, m) for m in held]
    generation = edit_and_resume(session_factory, su, w, daily_limit=100)

    reconcile(session_factory, w, generation, now)

    assert [msg(su, m) for m in held] == before
    after = msg(su, retry)
    # Stamped, so it still goes out, at the time the retry policy chose.
    assert (after["due_at"], after["schedule_generation"]) == (retry_at, generation)


def test_chunks_make_the_same_kind_of_plan_as_one_pass(session_factory, su, producer) -> None:
    from app.db.context import set_transaction_context
    from app.modules.campaigns.reconcile import ReconcileService
    from app.modules.campaigns.worker_repository import CampaignWorkerRepository
    from tests.support.pause_support import DEFAULT_PACING

    w = world(su, members=9)
    now = today_at(10)
    for i in range(9):
        add_message(su, w, i, due_at=now + timedelta(days=i), anchor_at=now - timedelta(days=1))
    generation = edit_and_resume(session_factory, su, w, daily_limit=4)
    cursor: dict = {}
    for _ in range(4):
        with session_factory() as session:
            set_transaction_context(session, workspace_id=w.ws)
            out = ReconcileService(CampaignWorkerRepository(session), default_pacing=DEFAULT_PACING).reconcile_batch(
                workspace_id=w.ws, campaign_id=w.campaign_id, generation=generation, limit=3, now=now, **cursor
            )
            session.commit()
        if out.fetched < 3:
            break
        cursor = {"after_due_at": out.last_due_at, "after_id": out.last_id}

    after = waiting(su, w)
    assert list(per_day(after).values()) == [4, 4, 1]
    assert all(b - a >= SPACING for a, b in zip(after, after[1:], strict=False))
    # One audit event for the whole pass, not one per chunk.
    assert audit_count(su, w, "campaign.schedule_replanned") == 1


def test_the_audit_event_describes_the_new_plan(session_factory, su, producer) -> None:
    w = world(su, members=3)
    now = today_at(10)
    for i in range(3):
        add_message(su, w, i, due_at=now + timedelta(days=i), anchor_at=now - timedelta(days=1))
    generation = edit_and_resume(session_factory, su, w, daily_limit=2)

    reconcile(session_factory, w, generation, now)
    reconcile(session_factory, w, generation, now)  # the second dispatch finds nothing

    rows = su.execute(
        "SELECT actor_kind, after_state FROM public.audit_events WHERE target_id=%s AND action='campaign.schedule_replanned'",
        [w.campaign_id],
    ).fetchall()
    assert len(rows) == 1 and rows[0][0] == "SYSTEM"
    state, due = rows[0][1], waiting(su, w)
    assert (state["emails_waiting"], state["daily_limit"], state["settings_revision"], state["schedule_generation"]) == (3, 2, 2, generation)
    assert datetime.fromisoformat(state["first_due_at"]) == due[0]
    assert datetime.fromisoformat(state["last_due_at"]) == due[-1]


# --- the campaign page --------------------------------------------------------


def next_send(session_factory, w: World, now: datetime):
    session, _ = api(session_factory, w)
    try:
        return campaign_next_send(session, w.ws, w.campaign_id, now=now)
    finally:
        session.close()


def test_the_page_shows_the_new_plan(session_factory, su, producer) -> None:
    w = world(su, members=5)
    limit(su, w, 50)
    now = today_at(10)
    for i in range(5):
        add_message(su, w, i, due_at=now + timedelta(days=i), anchor_at=now - timedelta(days=1))
    generation = edit_and_resume(session_factory, su, w, daily_limit=2)
    # Resumed but not planned again yet: no numbers from the old plan.
    preparing = next_send(session_factory, w, now)
    assert (preparing.reason, preparing.finishes_at) == ("PREPARING", None)

    reconcile(session_factory, w, generation, now)

    found = next_send(session_factory, w, now)
    assert found.per_day == 2
    # The last first email plus the 48 h its follow-up still waits.
    assert found.finishes_at == waiting(su, w)[-1] + timedelta(hours=48)


def test_the_page_shows_the_mailbox_limit_when_it_is_the_smaller_one(session_factory, su, producer) -> None:
    w = world(su)
    limit(su, w, 30)
    now = today_at(10)
    add_message(su, w, 0, step=w.step2, due_at=now + timedelta(hours=1), anchor_at=now - timedelta(days=9))
    generation = edit_and_resume(session_factory, su, w, daily_limit=100)
    reconcile(session_factory, w, generation, now)

    found = next_send(session_factory, w, now)
    assert found.per_day == 30
    assert found.finishes_at == waiting(su, w)[-1]  # nothing follows the last step


# --- the one-off script -------------------------------------------------------


@pytest.fixture(scope="module")
def script():
    path = Path(__file__).resolve().parents[1] / "scripts" / "i120_replan_campaign.py"
    spec = importlib.util.spec_from_file_location("i120_replan", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_script_dry_run_changes_nothing_then_apply_replans(session_factory, su, producer, script) -> None:
    w = world(su, members=6)
    limit(su, w, 50)
    now = datetime.now(UTC)
    # Already resumed with the new settings, still on the old plan.
    generation = edit_and_resume(session_factory, su, w, window_start_local=time(0, 0), window_end_local=time(23, 59), daily_limit=3)
    for i in range(6):
        add_message(su, w, i, due_at=now + timedelta(days=i + 1), anchor_at=now - timedelta(days=1), generation=generation)
    before, state = waiting(su, w), camp(su, w)

    dry = script.run(session_factory, w.campaign_id, apply=False)
    assert waiting(su, w) == before and camp(su, w) == state
    assert audit_count(su, w, "campaign.schedule_replanned") == 0
    assert (sum(dry.before.values()), sum(dry.after.values())) == (6, 6)
    assert dry.finish_after < dry.finish_before

    script.run(session_factory, w.campaign_id, apply=True)
    after = waiting(su, w)
    assert after[0] < now + timedelta(days=1) and max(per_day(after).values()) <= 3
    assert camp(su, w)["status"] == "RUNNING"
    assert camp(su, w)["schedule_generation"] == generation + 1
    assert su.execute(
        "SELECT count(*) FROM public.messages WHERE campaign_id=%s AND schedule_generation<>%s", [w.campaign_id, generation + 1]
    ).fetchone()[0] == 0
    assert audit_count(su, w, "campaign.schedule_replanned") == 1


def test_script_refuses_what_it_cannot_replan(session_factory, su, producer, script) -> None:
    with pytest.raises(SystemExit, match="not found"):
        script.run(session_factory, uuid.uuid4(), apply=False)
    w = world(su, status="PAUSED")
    with pytest.raises(SystemExit, match="PAUSED"):
        script.run(session_factory, w.campaign_id, apply=True)


# --- the script on every running campaign -------------------------------------


@pytest.fixture()
def fresh(monkeypatch):
    """(session factory, superuser) of a database with no other test's campaigns,
    which the script's main() also connects to."""
    with throwaway_database() as value, psycopg.connect(value, autocommit=True) as conn:
        engine = create_engine("postgresql+psycopg://" + value.split("://", 1)[1], future=True)
        factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)
        monkeypatch.setattr("app.db.session.make_session_factory", lambda settings: factory)
        yield factory, conn
        engine.dispose()


def old_plan(session_factory, su, *, emails: int = 6) -> World:
    """A running campaign allowed 3 a day whose emails still wait one per day."""
    w = world(su, members=emails)
    limit(su, w, 50)
    now = datetime.now(UTC)
    generation = edit_and_resume(session_factory, su, w, window_start_local=time(0, 0), window_end_local=time(23, 59), daily_limit=3)
    for i in range(emails):
        add_message(su, w, i, due_at=now + timedelta(days=i + 1), anchor_at=now - timedelta(days=1), generation=generation)
    return w


def line_of(out: str, w: World) -> str:
    [line] = [x for x in out.splitlines() if x.startswith(str(w.campaign_id))]
    return line


def test_all_running_dry_run_then_apply(fresh, producer, script, capsys) -> None:
    session_factory, su = fresh
    first, second = (old_plan(session_factory, su) for _ in range(2))  # two workspaces
    hyper, paused = old_plan(session_factory, su), old_plan(session_factory, su)
    su.execute("SET session_replication_role = replica")
    su.execute("UPDATE public.campaigns SET campaign_type='HYPER_PERSONALIZED' WHERE id=%s", [hyper.campaign_id])
    su.execute("SET session_replication_role = origin")
    pause(session_factory, su, paused)
    everyone = (first, second, hyper, paused)
    before = [(waiting(su, w), camp(su, w)) for w in everyone]

    assert script.main(["--all-running"]) == 0
    out = capsys.readouterr().out
    assert [(waiting(su, w), camp(su, w)) for w in everyone] == before
    for w in (first, second):
        words = line_of(out, w).split()
        assert words[1] == "6" and words[2:4] == ["1", "->"] and 1 < int(words[4]) <= 3
    assert "skipped: personalized" in line_of(out, hyper)
    assert str(paused.campaign_id) not in out
    assert "total: 3 running, 2 would be planned again, 1 skipped, 0 failed; 12 emails waiting, busiest day 2 ->" in out
    assert out.rstrip().endswith("DRY RUN (nothing changed)")

    assert script.main(["--all-running", "--apply"]) == 0
    assert "2 planned again, 1 skipped, 0 failed" in capsys.readouterr().out
    for w, (old, _) in zip((first, second), before, strict=False):
        assert waiting(su, w)[-1] < old[-1] and audit_count(su, w, "campaign.schedule_replanned") == 1
    assert [(waiting(su, w), camp(su, w)) for w in (hyper, paused)] == before[2:]


def test_all_running_goes_on_after_errors_and_reports_them(fresh, producer, script, capsys, monkeypatch) -> None:
    session_factory, su = fresh
    refused, broken, fine = (old_plan(session_factory, su) for _ in range(3))  # the oldest first
    su.execute("SET session_replication_role = replica")
    su.execute("UPDATE public.workspace_memberships SET role_code='MEMBER' WHERE workspace_id=%s", [refused.ws])
    su.execute("SET session_replication_role = origin")
    before = [waiting(su, w) for w in (refused, broken)]
    real_run = script.run

    def run(factory, campaign_id, *, apply):
        if campaign_id == broken.campaign_id:
            raise RuntimeError("connection lost\n[parameters: lead@secret.test]")
        return real_run(factory, campaign_id, apply=apply)

    monkeypatch.setattr(script, "run", run)

    assert script.main(["--all-running", "--apply"]) == 1

    out = capsys.readouterr().out
    assert "1 planned again, 0 skipped, 2 failed" in out
    assert f"FAILED {refused.campaign_id}" in out and "no active owner or manager" in out
    assert f"FAILED {broken.campaign_id}" in out and "RuntimeError: connection lost" in out
    assert "lead@secret.test" not in out
    assert [waiting(su, w) for w in (refused, broken)] == before
    assert audit_count(su, fine, "campaign.schedule_replanned") == 1


def test_script_needs_exactly_one_target(script) -> None:
    for argv in ([], [str(uuid.uuid4()), "--all-running"]):
        with pytest.raises(SystemExit):
            script.main(argv)
