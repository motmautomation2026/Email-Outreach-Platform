"""I-108: read_together and the one-round-trip request preamble, on a REAL
PostgreSQL behind a proxy that counts round trips. Nothing touches Supabase."""

# ruff: noqa: E402, E501
from __future__ import annotations

import uuid
from datetime import UTC, datetime
from urllib.parse import urlsplit

import pytest

pytest.importorskip("pgserver")
psycopg = pytest.importorskip("psycopg")

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.db.read_together import read_together, scope_statement
from tests.support.latency import DelayProxy
from tests.support.real_pg import throwaway_database


@pytest.fixture(scope="module")
def uri():
    with throwaway_database() as value:
        yield value


@pytest.fixture(scope="module")
def proxy(uri):
    parts = urlsplit(uri)
    if parts.port is None:
        pytest.skip("this server only listens on a unix socket")
    value = DelayProxy(("127.0.0.1", parts.port), 0)
    yield value
    value.close()


@pytest.fixture()
def session(uri, proxy):
    parts = urlsplit(uri)
    url = parts._replace(scheme="postgresql+psycopg", netloc=f"postgres@127.0.0.1:{proxy.port}").geturl()
    engine = create_engine(url)
    with Session(engine) as value:
        value.execute(text("SELECT 1"))  # connected, transaction open
        yield value
    engine.dispose()


def scalar(session, sql, **params):
    return lambda: session.execute(text(sql), params).scalar()


def test_independent_reads_share_one_round_trip(session, proxy) -> None:
    before = proxy.round_trips
    assert read_together(
        session, scalar(session, "SELECT CAST(:n AS int)", n=1), scalar(session, "SELECT 'two'")
    ) == [1, "two"]
    assert proxy.round_trips - before == 1


def test_dependent_queries_go_out_in_waves(session, proxy) -> None:
    def chain(start: int):
        def read():
            n = session.execute(text("SELECT CAST(:n AS int) + 1"), {"n": start}).scalar()
            return session.execute(text("SELECT CAST(:n AS int) * 10"), {"n": n}).scalar()

        return read

    before = proxy.round_trips
    assert read_together(session, chain(1), chain(2), scalar(session, "SELECT 7")) == [20, 30, 7]
    assert proxy.round_trips - before == 2


def test_nested_calls_join_the_outer_wave(session, proxy) -> None:
    before = proxy.round_trips
    nested = lambda: read_together(session, scalar(session, "SELECT 1"), scalar(session, "SELECT 2"))  # noqa: E731
    assert read_together(session, nested, scalar(session, "SELECT 3")) == [[1, 2], 3]
    assert proxy.round_trips - before == 1


def test_values_arrive_exactly_as_through_a_normal_execute(session) -> None:
    params = {
        "s": "it's 100% \\ \"quoted\" ; DROP TABLE leads; -- :x %s",
        "u": str(uuid.uuid4()),
        "l": ["a,b", 'c"d', "e'f"],
        "t": datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC),
        "n": None,
        "i": -5,
    }
    sql = text(
        "SELECT CAST(:s AS text) AS s, CAST(:u AS uuid) AS u, CAST(:l AS text[]) AS l,"
        " CAST(:t AS timestamptz) AS t, CAST(:n AS text) IS NULL AS n, 10 + :i AS i,"
        " '{\"a\": [1]}'::jsonb AS j, 'x' LIKE '%' AS p, 1.50::numeric AS d"
    )
    read = lambda: session.execute(sql, params).mappings().all()  # noqa: E731
    assert [dict(r) for r in read_together(session, read)[0]] == [dict(r) for r in read()]


def test_the_first_read_to_fail_decides_as_in_sequential_code(session) -> None:
    def slow():
        session.execute(text("SELECT 1"))
        session.execute(text("SELECT 2"))
        raise AppError("not_found", "first", status_code=404)

    def fast():
        raise AppError("other", "second", status_code=409)

    with pytest.raises(AppError, match="first"):
        read_together(session, slow, fast)
    # The session is back to normal afterwards.
    assert session.execute(text("SELECT 5")).scalar() == 5


def test_a_write_is_refused(session) -> None:
    with pytest.raises(RuntimeError, match="only runs SELECT"):
        read_together(session, scalar(session, "DELETE FROM leads"))


def test_scope_sets_role_and_workspace_for_the_reads(session, proxy) -> None:
    ws = uuid.uuid4()
    before = proxy.round_trips
    role, workspace = read_together(
        session,
        scalar(session, "SELECT current_user"),
        scalar(session, "SELECT current_setting('app.workspace_id')"),
        scope=scope_statement("app_api", ws),
    )
    assert (role, workspace) == ("app_api", str(ws))
    assert proxy.round_trips - before == 1
    session.rollback()  # transaction-local, like SET LOCAL ROLE
    assert session.execute(text("SELECT current_user")).scalar() == "postgres"
