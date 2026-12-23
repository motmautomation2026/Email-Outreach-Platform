"""CC/BCC columns (ADR-0027 / migration 0058) against a REAL PostgreSQL
(pgserver): defaults, CHECKs, grants, the campaign/message guards and erasure.
Nothing touches Supabase."""

# ruff: noqa: E402, E501
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

pytest.importorskip("pgserver")
psycopg = pytest.importorskip("psycopg")

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from tests.support.pause_support import add_message, draft_world, force_status, world
from tests.support.real_pg import throwaway_database
from tests.test_erased_lead_i92_real_db import erase

pytestmark = pytest.mark.filterwarnings("ignore")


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


def one(su, sql, *params):
    return su.execute(sql, list(params)).fetchone()


def test_existing_rows_read_as_no_cc_and_participant_replies_stop(su) -> None:
    w = draft_world(su)
    assert one(su, "SELECT email_cc, email_bcc, stop_on_participant_reply FROM public.campaigns WHERE id=%s", w.campaign_id) == ([], [], True)
    assert one(su, "SELECT email_cc_mode, email_cc, email_bcc FROM public.sequence_steps WHERE id=%s", w.step1) == ("INHERIT", [], [])


def test_checks_refuse_more_than_five_a_null_entry_and_an_unknown_mode(su) -> None:
    w = draft_world(su)
    six = [f"a{i}@x.test" for i in range(6)]
    with pytest.raises(psycopg.errors.CheckViolation):
        su.execute("UPDATE public.campaigns SET email_cc=%s WHERE id=%s", [six, w.campaign_id])
    with pytest.raises(psycopg.errors.CheckViolation):
        su.execute("UPDATE public.campaigns SET email_bcc=ARRAY[NULL::text] WHERE id=%s", [w.campaign_id])
    with pytest.raises(psycopg.errors.CheckViolation):
        su.execute("UPDATE public.sequence_steps SET email_cc_mode='ALWAYS' WHERE id=%s", [w.step1])
    su.execute("UPDATE public.campaigns SET email_cc=%s WHERE id=%s", [six[:5], w.campaign_id])


def test_campaign_cc_changes_only_in_draft_or_paused(su) -> None:
    w = world(su, status="RUNNING")
    with pytest.raises(psycopg.errors.CheckViolation, match="Pause before changing CC/BCC"):
        su.execute("UPDATE public.campaigns SET email_cc=ARRAY['cc@x.test'] WHERE id=%s", [w.campaign_id])
    with pytest.raises(psycopg.errors.CheckViolation, match="Pause before changing CC/BCC"):
        su.execute("UPDATE public.campaigns SET stop_on_participant_reply=false WHERE id=%s", [w.campaign_id])
    force_status(su, w, "PAUSED")
    su.execute("UPDATE public.campaigns SET email_cc=ARRAY['cc@x.test'] WHERE id=%s", [w.campaign_id])
    # Other columns still update on a running campaign.
    force_status(su, w, "RUNNING")
    su.execute("UPDATE public.campaigns SET name='Renamed' WHERE id=%s", [w.campaign_id])


def test_rendered_message_cc_is_immutable(su) -> None:
    w = world(su)
    m = add_message(su, w, 0, due_at=datetime.now(UTC) + timedelta(hours=1))
    with pytest.raises(psycopg.errors.CheckViolation, match="immutable"):
        su.execute("UPDATE public.messages SET cc_addresses=ARRAY['x@y.test'] WHERE id=%s", [m])


def test_grants(su) -> None:
    def priv(role, table, column, kind):
        return one(su, "SELECT has_column_privilege(%s, %s, %s, %s)", role, f"public.{table}", column, kind)[0]

    assert priv("app_api", "campaigns", "email_bcc", "UPDATE")
    assert priv("app_api", "sequence_steps", "email_bcc", "INSERT")
    assert priv("app_worker_general", "messages", "bcc_addresses", "UPDATE")
    assert priv("app_api", "messages", "cc_addresses", "INSERT")
    assert not priv("app_api", "messages", "cc_addresses", "UPDATE")
    assert not priv("app_worker_send", "messages", "cc_addresses", "UPDATE")


def test_erasing_a_lead_clears_its_messages_cc(session_factory, su) -> None:
    w = world(su)
    m = add_message(su, w, 0, status="SENT", due_at=datetime.now(UTC) - timedelta(days=1))
    su.execute("SET session_replication_role = replica")
    su.execute(
        "UPDATE public.messages SET cc_addresses=ARRAY['assistant@target0.test'], bcc_addresses=ARRAY['crm@acme.test'] WHERE id=%s",
        [m],
    )
    su.execute("SET session_replication_role = origin")
    erase(session_factory, su, w, w.lead_ids[0])
    assert one(su, "SELECT cc_addresses, bcc_addresses FROM public.messages WHERE id=%s", m) == ([], [])
