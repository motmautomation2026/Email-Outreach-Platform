"""Leads list `sort` against a REAL PostgreSQL (pgserver, Supabase-like mimic).

The backend login (MIGRATOR) runs the queries with SET LOCAL ROLE app_api, so RLS
and grants apply. Covers every ordering with keyset paging across pages (ties,
NULL/blank names and companies), the combination with q/status/list_id, cursor
and sort validation, and that no ordering reaches another tenant's leads.
Nothing touches the production-linked Supabase project.
"""

# ruff: noqa: E402, E501
from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

pytest.importorskip("pgserver")
psycopg = pytest.importorskip("psycopg")

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from app.api.deps import WorkspaceContext, get_db, get_workspace_context
from app.core.errors import AppError
from app.db.context import set_transaction_context
from app.main import app
from app.modules.leads.service import LeadService
from tests.support.real_pg import MIGRATOR, as_user, throwaway_database
from tests.support.real_seed import World, _insert, seed_world

pytestmark = pytest.mark.filterwarnings("ignore")

BASE = datetime(2026, 1, 1, tzinfo=UTC)
# (first, last, company, email, age_minutes, archived). Distinct first letters keep
# the expected order independent of the database collation; two rows share a
# created_at, three share a name and company, several have no name or company.
LEADS = [
    ("alice", "Zed", "acme", "Alice@sort.test", 1, False),
    ("Bob", "Young", "Beta Corp", "bob@sort.test", 2, False),
    ("carl", "Xu", None, "carl@sort.test", 3, False),
    ("Dana", None, "  ", "dana@sort.test", 3, False),
    ("Erin", "Same", "Echo", "erin1@sort.test", 4, False),
    ("Erin", "Same", "Echo", "erin2@sort.test", 5, False),
    ("Erin", "Same", "Echo", "erin3@sort.test", 6, False),
    (None, None, "Foxtrot", "noname1@sort.test", 7, False),
    ("", "  ", None, "noname2@sort.test", 8, False),
    ("frank", None, "golf", "frank@sort.test", 9, False),
    ("Gina", "Vale", "Hotel", "gina@sort.test", 10, False),
    ("Zoe", "Arch", "Zulu", "zoe@sort.test", 11, True),
]
SORTS = [
    "created_desc", "created_asc", "name_asc", "name_desc",
    "email_asc", "email_desc", "company_asc", "company_desc",
]


@pytest.fixture(scope="module")
def uri():
    with throwaway_database(supabase_like=True) as value:
        yield value


@pytest.fixture(scope="module")
def session_factory(uri):
    login = as_user(uri, MIGRATOR)
    engine = create_engine("postgresql+psycopg://" + login.split("://", 1)[1], future=True)
    yield sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)
    engine.dispose()


def add_lead(su, ws, first, last, company, email, age, archived=False) -> uuid.UUID:
    lead_id = uuid.uuid4()
    stamp = BASE - timedelta(minutes=age)
    _insert(
        su, "leads", id=lead_id, workspace_id=ws, original_address=email,
        canonical_address=email.lower(), first_name=first, last_name=last, company=company,
        status="ARCHIVED" if archived else "ACTIVE", archived_at=stamp if archived else None,
        created_at=stamp, updated_at=stamp,
    )
    return lead_id


@pytest.fixture(scope="module")
def world(uri):
    """Our tenant (seed leads Lead0-2 plus LEADS, list "Picked" holding two of
    them) and another tenant with a look-alike lead that must never show."""
    su = psycopg.connect(uri, autocommit=True)
    w = seed_world(su, running=False)
    other = seed_world(su, running=False)
    su.execute("SET session_replication_role = replica")
    # The seed's own leads get a fixed, older created_at so every order is known.
    su.execute("UPDATE public.leads SET created_at = %s WHERE workspace_id = %s",
               [BASE - timedelta(days=1), w.ws])
    ids = {row[3]: add_lead(su, w.ws, *row) for row in LEADS}
    add_lead(su, other.ws, "aaron", "Other", "aaa", "aaron@other.test", 0)
    list_id = uuid.uuid4()
    _insert(su, "lead_lists", id=list_id, workspace_id=w.ws, name="Picked")
    for email in ("bob@sort.test", "erin2@sort.test"):
        _insert(su, "lead_list_memberships", workspace_id=w.ws, list_id=list_id, lead_id=ids[email])
    su.execute("SET session_replication_role = origin")
    su.close()
    return w, list_id


def api(session_factory, w: World) -> tuple[Session, WorkspaceContext]:
    session = session_factory()
    session.execute(text("SET LOCAL ROLE app_api"))
    set_transaction_context(session, user_id=w.member, workspace_id=w.ws)
    return session, WorkspaceContext(workspace_id=w.ws, user_id=w.member, role_code="MEMBER")


def list_pages(session_factory, w: World, *, limit: int, **filters) -> list[list]:
    """Every page of a listing, following the cursor."""
    session, ctx = api(session_factory, w)
    try:
        pages, cursor = [], None
        for _ in range(50):
            page = LeadService(session).list_leads(
                ctx, limit=limit, cursor=cursor, query=filters.get("query"),
                status=filters.get("status", "ALL"), list_id=filters.get("list_id"),
                sort=filters.get("sort"),
            )
            pages.append(page.items)
            cursor = page.next_cursor
            if cursor is None:
                return pages
        raise AssertionError("paging did not terminate")
    finally:
        session.close()


def expected_order(session_factory, w: World, sort: str, **filters) -> list[uuid.UUID]:
    """The order the spec defines, computed in Python from the rows themselves."""
    rows = [i for page in list_pages(session_factory, w, limit=100, **filters) for i in page]
    field, direction = sort.rsplit("_", 1)

    def key(i):
        if field == "created":
            return i.created_at
        if field == "email":
            return i.email.lower()
        raw = " ".join(p for p in (i.first_name, i.last_name) if p) if field == "name" else i.company
        return (raw or "").strip().lower() or None

    present = sorted((i for i in rows if key(i) is not None), key=lambda i: (key(i), i.id),
                     reverse=direction == "desc")
    missing = sorted((i for i in rows if key(i) is None), key=lambda i: i.id,
                     reverse=direction == "desc")
    return [i.id for i in present + missing]


@pytest.mark.parametrize("sort", SORTS)
def test_each_sort_pages_without_gaps_or_repeats(session_factory, world, sort) -> None:
    w, _ = world
    pages = list_pages(session_factory, w, limit=5, sort=sort)
    assert len(pages) == 3 and [len(p) for p in pages] == [5, 5, 5]
    ids = [i.id for page in pages for i in page]
    assert len(set(ids)) == 15
    assert ids == expected_order(session_factory, w, sort)


def test_orders_are_case_insensitive_with_nulls_last_both_ways(session_factory, world) -> None:
    w, _ = world

    def names(sort):
        return [i.email for page in list_pages(session_factory, w, limit=4, sort=sort) for i in page]

    by_name = names("name_asc")
    assert by_name[:2] == ["Alice@sort.test", "bob@sort.test"]
    assert set(by_name[-2:]) == {"noname1@sort.test", "noname2@sort.test"}
    assert set(names("name_desc")[-2:]) == {"noname1@sort.test", "noname2@sort.test"}
    assert names("name_desc")[0] == "zoe@sort.test"
    assert set(names("company_asc")[-3:]) == set(names("company_desc")[-3:]) == {
        "carl@sort.test", "dana@sort.test", "noname2@sort.test"}
    assert names("email_asc")[0] == "Alice@sort.test"
    created = names("created_desc")
    assert created[0] == "Alice@sort.test"
    assert not any(e.endswith("@sort.test") for e in created[-3:])  # the older seed leads


def test_single_row_pages_walk_ties_and_the_null_tail(session_factory, world) -> None:
    w, _ = world
    for sort in ("name_desc", "company_asc", "created_asc"):
        ids = [i.id for page in list_pages(session_factory, w, limit=1, sort=sort) for i in page]
        assert ids == expected_order(session_factory, w, sort)


def test_sort_combines_with_search_status_and_list(session_factory, world) -> None:
    w, list_id = world
    same = list_pages(session_factory, w, limit=1, sort="name_desc", query="same", status="ACTIVE")
    ids = [i.id for page in same for i in page]
    assert len(ids) == 3 and ids == sorted(ids, reverse=True)  # tie on name: id order

    archived = list_pages(session_factory, w, limit=5, sort="company_asc", status="ARCHIVED")
    assert [i.email for page in archived for i in page] == ["zoe@sort.test"]
    active = [i.email for page in list_pages(session_factory, w, limit=5, sort="name_desc", status="ACTIVE") for i in page]
    assert "zoe@sort.test" not in active and len(active) == 14

    picked = list_pages(session_factory, w, limit=1, sort="email_desc", list_id=list_id)
    assert [i.email for page in picked for i in page] == ["erin2@sort.test", "bob@sort.test"]


def test_no_ordering_reaches_another_tenant(session_factory, world) -> None:
    w, _ = world
    for sort in (None, *SORTS):
        emails = [i.email for page in list_pages(session_factory, w, limit=7, sort=sort) for i in page]
        assert len(emails) == 15 and "aaron@other.test" not in emails
    # Even without the workspace filter, RLS alone hides the other tenant's rows.
    session, _ = api(session_factory, w)
    try:
        seen = session.execute(text("SELECT count(*) FROM leads WHERE original_address = 'aaron@other.test'")).scalar()
        assert seen == 0
    finally:
        session.close()


def test_a_cursor_only_continues_its_own_ordering(session_factory, world) -> None:
    w, _ = world
    session, ctx = api(session_factory, w)
    service = LeadService(session)

    def first_cursor(sort):
        page = service.list_leads(ctx, limit=1, cursor=None, query=None, status="ALL", list_id=None, sort=sort)
        assert page.next_cursor
        return page.next_cursor

    try:
        by_name, by_id = first_cursor("name_asc"), first_cursor(None)
        for cursor, sort in ((by_name, "name_desc"), (by_name, "email_asc"), (by_id, "name_asc"),
                             (by_name, None), ("garbage", "name_asc")):
            with pytest.raises(AppError) as info:
                service.list_leads(ctx, limit=1, cursor=cursor, query=None, status="ALL", list_id=None, sort=sort)
            assert info.value.status_code == 422
    finally:
        session.close()


def test_api_accepts_known_sorts_and_rejects_unknown_ones(session_factory, world) -> None:
    w, _ = world
    session, ctx = api(session_factory, w)
    app.dependency_overrides[get_db] = lambda: session
    app.dependency_overrides[get_workspace_context] = lambda: ctx
    try:
        client = TestClient(app)
        base = f"/api/v1/workspaces/{w.ws}/leads"
        first = client.get(base, params={"sort": "name_asc", "limit": 2, "status": "ALL"})
        assert first.status_code == 200
        body = first.json()
        assert [i["email"] for i in body["items"]] == ["Alice@sort.test", "bob@sort.test"]
        nxt = client.get(base, params={"sort": "name_asc", "limit": 2, "status": "ALL", "cursor": body["next_cursor"]})
        assert nxt.status_code == 200 and nxt.json()["items"][0]["email"] == "carl@sort.test"
        mismatch = client.get(base, params={"sort": "email_asc", "cursor": body["next_cursor"]})
        assert mismatch.status_code == 422
        assert client.get(base, params={"sort": "newest"}).status_code == 422
        assert client.get(base, params={"sort": ""}).status_code == 422
    finally:
        app.dependency_overrides.clear()
        session.close()


def test_page_numbers_match_the_cursor_and_count_the_filter(session_factory, world) -> None:
    """SCRUM-100: page + total, in the same order and scope as the cursor."""
    w, list_id = world
    session, ctx = api(session_factory, w)
    app.dependency_overrides[get_db] = lambda: session
    app.dependency_overrides[get_workspace_context] = lambda: ctx
    try:
        client = TestClient(app)
        base = f"/api/v1/workspaces/{w.ws}/leads"

        def get(**params):
            return client.get(base, params={"limit": 4, "status": "ALL", "sort": "name_asc", **params})

        pages = [get(page=n).json() for n in (1, 2, 3, 4, 5)]
        assert {p["total"] for p in pages} == {15}  # the other tenant's lead is not counted
        assert [len(p["items"]) for p in pages] == [4, 4, 4, 3, 0]
        by_cursor = [str(i.id) for p in list_pages(session_factory, w, limit=4, sort="name_asc") for i in p]
        assert [i["id"] for p in pages for i in p["items"]] == by_cursor

        assert get(page=1, status="ACTIVE").json()["total"] == 14
        assert get(page=1, q="same").json()["total"] == 3
        assert get(page=1, list_id=str(list_id)).json()["total"] == 2
        assert get().json()["total"] is None
        assert get(page=0).status_code == 422
        assert get(page=2, cursor="x").status_code == 422
    finally:
        app.dependency_overrides.clear()
        session.close()
