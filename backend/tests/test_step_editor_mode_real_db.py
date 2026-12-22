"""The email step editing mode (ADR-0025 / migration 0055) against a REAL
PostgreSQL (pgserver): default, CHECK, app_api grants, the API save path,
duplication, and the frozen-sequence guard. Nothing touches Supabase."""

# ruff: noqa: E402, E501
from __future__ import annotations

import pytest

pytest.importorskip("pgserver")
psycopg = pytest.importorskip("psycopg")

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from tests.support.pause_support import draft_world
from tests.support.real_pg import throwaway_database
from tests.test_campaign_paused_edits_real_db import edit, freeze, paused_world, update_step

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


def mode(su, step_id) -> str:
    return su.execute(
        "SELECT email_editor_mode FROM public.sequence_steps WHERE id=%s", [step_id]
    ).fetchone()[0]


def test_existing_steps_read_visual_and_the_check_refuses_other_values(su) -> None:
    w = draft_world(su)
    assert mode(su, w.step1) == "VISUAL"
    assert mode(su, w.wait) == "VISUAL"
    with pytest.raises(psycopg.errors.CheckViolation):
        su.execute(
            "UPDATE public.sequence_steps SET email_editor_mode='SOURCE' WHERE id=%s",
            [w.step1],
        )


def test_api_saves_the_mode_and_keeps_it_on_content_only_saves(session_factory, su) -> None:
    w = draft_world(su)
    body = '<table bgcolor="#ffffff"><tr><td class="x">Hi</td></tr></table>'
    out = update_step(session_factory, su, w, w.step1, email_body_html=body, email_editor_mode="HTML")
    assert out.email_editor_mode == "HTML" and out.email_body_html == body
    assert mode(su, w.step1) == "HTML"
    update_step(session_factory, su, w, w.step1, email_subject="New subject")
    assert mode(su, w.step1) == "HTML"
    update_step(session_factory, su, w, w.step1, email_editor_mode="VISUAL")
    assert mode(su, w.step1) == "VISUAL"


def test_duplicate_copies_the_mode(session_factory, su) -> None:
    w = draft_world(su)
    update_step(session_factory, su, w, w.step2, email_editor_mode="HTML")
    sequence = edit(
        session_factory,
        w,
        "MANAGER",
        lambda svc, ctx: svc.duplicate_step(ctx, w.campaign_id, w.step2),
    )
    emails = [s for s in sequence.steps if s.kind == "EMAIL"]
    assert [s.email_editor_mode for s in emails] == ["VISUAL", "HTML", "HTML"]


def test_paused_campaign_may_change_the_mode_but_a_running_one_may_not(session_factory, su) -> None:
    w = paused_world(su)
    update_step(session_factory, su, w, w.step1, email_editor_mode="HTML")
    assert mode(su, w.step1) == "HTML"

    # A frozen sequence that is not paused: the guard refuses every change
    # (triggers also fire for the superuser).
    frozen = draft_world(su)
    freeze(su, frozen)
    with pytest.raises(psycopg.errors.CheckViolation, match="immutable"):
        su.execute(
            "UPDATE public.sequence_steps SET email_editor_mode='HTML' WHERE id=%s",
            [frozen.step1],
        )
