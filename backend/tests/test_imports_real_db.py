"""CSV import row outcomes against a REAL PostgreSQL (throwaway pgserver).

The worker's own process_batch runs as app_worker_general (grants, the result
shape CHECK and the import-kind guard trigger all enforced) and the results are
read back as app_api. Proves every data row ends with exactly one result and a
reason, across batches, and that the per-reason summary adds up.
"""

# ruff: noqa: E402, E501
from __future__ import annotations

import uuid
from itertools import islice

import pytest

pytest.importorskip("pgserver")
psycopg = pytest.importorskip("psycopg")

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.api.deps import WorkspaceContext
from app.core.config import Settings
from app.db.context import enter_worker_scope, set_transaction_context
from app.modules.imports.csv_parsing import decode_csv_bytes, iter_csv_rows, parse_csv_preview
from app.modules.imports.service import ImportService
from tests.support.real_pg import throwaway_database
from tests.support.real_seed import World, _insert, seed_world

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


def _service(session) -> ImportService:
    return ImportService(session, settings=Settings.current(), storage=object())  # type: ignore[arg-type]


def run_import(su, session_factory, w: World, kind: str, csv_text: str, *, batch_size: int):
    settings = Settings.current()
    csv_text = decode_csv_bytes(csv_text.encode("utf-8"))  # as the worker reads the stored file
    total = parse_csv_preview(csv_text, settings=settings).total_rows
    job_id = uuid.uuid4()
    su.execute("SET session_replication_role = replica")
    _insert(
        su, "import_jobs", id=job_id, workspace_id=w.ws, initiator_id=w.owner,
        storage_object_key=f"workspace/{w.ws}/imports/{job_id}.csv", storage_object_version="1",
        storage_object_digest="f" * 64, import_kind=kind,
        mapping={"columns": {"email": "email", **({"first_name": "first_name"} if kind == "LEADS" else {})}},
        status="PENDING", total_rows=total,
    )
    su.execute("SET session_replication_role = origin")
    for _ in range(total + 2):
        with session_factory() as session:
            enter_worker_scope(session, workspace_id=w.ws, role_name="app_worker_general")
            service = _service(session)
            # The worker's own lease claim, as each redelivered chunk does.
            job = service.claim(workspace_id=w.ws, import_id=job_id, lease_owner="t")
            assert job is not None
            batch = list(islice(iter_csv_rows(csv_text, start_row=job["row_cursor"]), batch_size))
            finished = service.process_batch(
                workspace_id=w.ws, import_id=job_id, job=job, batch=batch, lease_owner="t"
            )
            session.commit()
        if finished:
            return job_id
    raise AssertionError("import never finished")


def read_results(session_factory, w: World, job_id):
    with session_factory() as session:
        session.execute(text("SET LOCAL ROLE app_api"))
        set_transaction_context(session, user_id=w.owner, workspace_id=w.ws)
        context = WorkspaceContext(workspace_id=w.ws, user_id=w.owner, role_code="OWNER")
        page = _service(session).list_row_results(context, job_id, limit=100, cursor=None)
        job = _service(session).get_job(context, job_id)
    return job, page


def test_every_row_has_one_result_with_a_reason_across_batches(su, session_factory) -> None:
    w = seed_world(su, running=False, enroll_first=False, members=0)
    # An address suppressed before the lead import, and a lead that already exists.
    sup_job = run_import(su, session_factory, w, "SUPPRESSION", "email\nsup@x.com\nSUP@x.com\n", batch_size=1)
    run_import(su, session_factory, w, "LEADS", "email,first_name\nold@x.com,Old\n", batch_size=10)

    csv_text = (
        "﻿email,first_name\n"
        "a@x.com,\"Doe, A\"\n"          # 1 imported (quoted comma)
        "not-an-email,B\n"               # 2 invalid email
        "\n"                             # blank line: not a row
        ",C\n"                           # 3 missing email
        "   \n"                          # whitespace-only: not a row
        "old@x.com,Changed\n"            # 4 already exists (not updated)
        "sup@x.com,S\n"                  # 5 imported (suppression applies at send time)
        "A@X.com,Again\n"                # 6 duplicate of row 1, in a later batch
        f"long@x.com,{'n' * 201}\n"      # 7 rejected: name too long (used to fail the whole job)
        "last@x.com,Z"                   # 8 imported, no trailing newline
    )
    job_id = run_import(su, session_factory, w, "LEADS", csv_text, batch_size=3)
    job, page = read_results(session_factory, w, job_id)

    outcomes = [(r.row_number, r.status, (r.validation_reason or "").split(":")[0] or None) for r in page.items]
    assert outcomes == [
        (1, "ACCEPTED", None),
        (2, "REJECTED", "invalid_email"),
        (3, "REJECTED", "missing_email"),
        (4, "DUPLICATE", "already_exists"),
        (5, "ACCEPTED", None),
        (6, "DUPLICATE", "duplicate_in_file"),
        (7, "REJECTED", "invalid_field"),
        (8, "ACCEPTED", None),
    ]
    assert job.status == "COMPLETED_WITH_ERRORS"
    assert (job.total_rows, job.processed_rows) == (8, 8)
    assert (job.accepted_rows, job.duplicate_rows, job.rejected_rows) == (3, 2, 3)
    summary = {(s.status, s.reason): s.count for s in page.summary}
    assert summary == {
        ("ACCEPTED", None): 3,
        ("DUPLICATE", "already_exists"): 1,
        ("DUPLICATE", "duplicate_in_file"): 1,
        ("REJECTED", "invalid_email"): 1,
        ("REJECTED", "invalid_field"): 1,
        ("REJECTED", "missing_email"): 1,
    }
    assert sum(summary.values()) == job.total_rows
    # The existing lead was matched, never overwritten.
    assert su.execute("SELECT first_name FROM public.leads WHERE workspace_id=%s AND canonical_address='old@x.com'", [w.ws]).fetchone()[0] == "Old"

    _, sup_page = read_results(session_factory, w, sup_job)
    assert [(r.status, r.validation_reason) for r in sup_page.items] == [
        ("ACCEPTED", None),
        ("DUPLICATE", "duplicate_in_file"),
    ]
