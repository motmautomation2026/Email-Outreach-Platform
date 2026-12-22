"""I-86: select and delete many leads at once, against a REAL PostgreSQL (pgserver).

"Delete" keeps its ADR-0015 meaning (app_erase_lead, the single-delete command):
unsent emails are skipped, enrollments stopped, personal data redacted. See
docs/adr/0026-planning-recovery-bulk-lead-delete-campaign-leads-sheet.md §5.
No email is sent.
"""

# ruff: noqa: E402, E501, F401, F811
from __future__ import annotations

import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

pytest.importorskip("pgserver")
psycopg = pytest.importorskip("psycopg")

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.core.errors import AppError
from app.modules.erasure.service import ErasureService
from app.schemas.erasure import LeadBulkDeleteIn, LeadDeleteFilter
from tests.support.pause_support import add_message, api, discoverable, msg, world
from tests.test_campaign_supplement_real_db import session_factory, su, uri

pytestmark = pytest.mark.filterwarnings("ignore")


def bulk(session_factory, w, role: str = "OWNER", **payload):
    if not payload.get("dry_run") and "ids" in payload:
        payload.setdefault("expected_count", len(set(payload["ids"])))
    session, ctx = api(session_factory, w, role)
    try:
        out = ErasureService(session).bulk_delete_leads(ctx, LeadBulkDeleteIn(**payload))
        session.commit()
        return out
    finally:
        session.close()


def erased(su, lead_id) -> bool:
    return su.execute("SELECT erased_at IS NOT NULL FROM public.leads WHERE id=%s", [lead_id]).fetchone()[0]


def test_deleting_an_enrolled_lead_cancels_its_unsent_emails_and_they_never_send(session_factory, su) -> None:
    w = world(su, status="RUNNING", members=3)
    due = datetime.now(UTC) - timedelta(minutes=1)
    message = add_message(su, w, 0, due_at=due)
    assert message in discoverable(session_factory, w, datetime.now(UTC))

    preview = bulk(session_factory, w, ids=[w.lead_ids[0], w.lead_ids[1]], dry_run=True)
    assert (preview.matched, preview.in_active_campaigns, preview.deleted) == (2, 1, 0)
    assert not erased(su, w.lead_ids[0])  # a dry run changes nothing

    out = bulk(session_factory, w, ids=[w.lead_ids[0], w.lead_ids[1]], confirm="DELETE")
    assert (out.deleted, out.skipped) == (2, 0)
    assert erased(su, w.lead_ids[0]) and erased(su, w.lead_ids[1])
    assert msg(su, message)["status"] == "SKIPPED"
    assert su.execute(
        "SELECT state, stop_reason FROM public.campaign_enrollments WHERE lead_id=%s", [w.lead_ids[0]]
    ).fetchone() == ("STOPPED", "ERASED")
    assert message not in discoverable(session_factory, w, datetime.now(UTC) + timedelta(days=1))
    assert su.execute(
        "SELECT count(*) FROM public.audit_events WHERE target_id=%s AND action='lead.erase'", [w.lead_ids[0]]
    ).fetchone()[0] == 1


def test_a_repeat_call_is_idempotent(session_factory, su) -> None:
    w = world(su, members=2)
    first = bulk(session_factory, w, ids=list(w.lead_ids), confirm="DELETE")
    assert first.deleted == 2
    again = bulk(session_factory, w, ids=list(w.lead_ids), confirm="DELETE")
    assert (again.deleted, again.skipped, again.skipped_reasons) == (0, 2, {"already_deleted": 2})


def test_ids_of_another_workspace_are_rejected_and_untouched(session_factory, su) -> None:
    w, other = world(su, members=1), world(su, members=1)
    out = bulk(session_factory, w, ids=[other.lead_ids[0], w.lead_ids[0]], confirm="DELETE")
    assert (out.deleted, out.skipped_reasons) == (1, {"not_found": 1})
    assert not erased(su, other.lead_ids[0])
    assert erased(su, w.lead_ids[0])


def test_only_admins_and_owners_may_delete(session_factory, su) -> None:
    w = world(su, members=1)
    for role in ("MANAGER", "MEMBER"):
        with pytest.raises(AppError) as info:
            bulk(session_factory, w, role, ids=[w.lead_ids[0]], confirm="DELETE")
        assert info.value.status_code == 403
    assert not erased(su, w.lead_ids[0])


def test_the_confirmation_word_is_checked_server_side(session_factory, su) -> None:
    w = world(su, members=1)
    with pytest.raises(AppError) as info:
        bulk(session_factory, w, ids=[w.lead_ids[0]], confirm="delete please")
    assert info.value.status_code == 422
    assert not erased(su, w.lead_ids[0])


def test_delete_everything_matching_a_filter(session_factory, su, monkeypatch) -> None:
    w = world(su, members=3)
    target = su.execute("SELECT canonical_address FROM public.leads WHERE id=%s", [w.lead_ids[1]]).fetchone()[0]
    out = bulk(session_factory, w, filter=LeadDeleteFilter(q=target, status="ALL"), confirm="DELETE", expected_count=1)
    assert (out.matched, out.deleted) == (1, 1)
    assert erased(su, w.lead_ids[1]) and not erased(su, w.lead_ids[0])

    import app.modules.erasure.service as module

    monkeypatch.setattr(module, "MAX_BULK_DELETE", 1)
    with pytest.raises(AppError) as info:
        bulk(session_factory, w, filter=LeadDeleteFilter(status="ALL"), confirm="DELETE", expected_count=1)
    assert info.value.status_code == 422
    assert not erased(su, w.lead_ids[0])


def test_a_lead_with_a_send_in_flight_is_skipped_with_a_reason(session_factory, su) -> None:
    w = world(su, members=2)
    add_message(su, w, 0, status="QUEUED", due_at=datetime.now(UTC))
    out = bulk(session_factory, w, ids=list(w.lead_ids), confirm="DELETE")
    assert (out.deleted, out.skipped_reasons) == (1, {"send_in_flight": 1})
    assert not erased(su, w.lead_ids[0])


def test_ids_or_filter_exactly_one_and_at_most_1000_ids() -> None:
    with pytest.raises(ValueError):
        LeadBulkDeleteIn(confirm="DELETE")
    with pytest.raises(ValueError):
        LeadBulkDeleteIn(ids=[uuid.uuid4()], confirm="DELETE")  # no expected_count
    with pytest.raises(ValueError):
        LeadBulkDeleteIn(ids=[uuid.uuid4()], filter=LeadDeleteFilter(), confirm="DELETE")
    with pytest.raises(ValueError):
        LeadBulkDeleteIn(ids=[uuid.uuid4() for _ in range(1001)], confirm="DELETE")


def test_a_changed_count_is_refused_with_409_and_deletes_nothing(session_factory, su) -> None:
    """F1: the user confirmed N; if the filter now matches a different number,
    nothing is deleted and the dialog must review again."""
    w = world(su, members=3)
    active = LeadDeleteFilter(status="ACTIVE")
    preview = bulk(session_factory, w, filter=active, dry_run=True)
    su.execute("UPDATE public.leads SET status='ARCHIVED', archived_at=now() WHERE id=%s", [w.lead_ids[2]])
    with pytest.raises(AppError) as info:
        bulk(session_factory, w, filter=active, confirm="DELETE", expected_count=preview.matched)
    assert (info.value.status_code, info.value.code) == (409, "count_changed")
    assert info.value.message == "The number of matching leads changed, review again"
    assert not any(erased(su, i) for i in w.lead_ids)

    with pytest.raises(AppError) as info:
        bulk(session_factory, w, ids=[w.lead_ids[0]], confirm="DELETE", expected_count=2)
    assert info.value.status_code == 409
    assert not erased(su, w.lead_ids[0])


def test_above_the_threshold_the_server_wants_the_count_typed(session_factory, su, monkeypatch) -> None:
    import app.modules.erasure.service as module

    monkeypatch.setattr(module, "TYPE_COUNT_ABOVE", 1)
    w = world(su, members=2)
    with pytest.raises(AppError) as info:
        bulk(session_factory, w, ids=list(w.lead_ids), confirm="DELETE")
    assert info.value.status_code == 422
    assert not erased(su, w.lead_ids[0])
    out = bulk(session_factory, w, ids=list(w.lead_ids), confirm="2")
    assert out.deleted == 2


def test_batches_commit_separately_and_keep_audit_skips_and_idempotency(session_factory, su, monkeypatch) -> None:
    """F2: one transaction per batch; the role and context are restored after each
    commit, so every later batch still runs as app_api for this workspace."""
    import app.modules.erasure.service as module

    monkeypatch.setattr(module, "DELETE_BATCH", 1)
    w = world(su, members=3)
    add_message(su, w, 1, status="QUEUED", due_at=datetime.now(UTC))
    out = bulk(session_factory, w, ids=list(w.lead_ids), confirm="DELETE")
    assert (out.deleted, out.skipped_reasons) == (2, {"send_in_flight": 1})
    assert [erased(su, i) for i in w.lead_ids] == [True, False, True]
    assert su.execute(
        "SELECT count(*) FROM public.audit_events WHERE action='lead.erase' AND target_id = ANY(%s)",
        [list(w.lead_ids)],
    ).fetchone()[0] == 2
    again = bulk(session_factory, w, ids=list(w.lead_ids), confirm="DELETE")
    assert (again.deleted, again.skipped_reasons) == (0, {"already_deleted": 2, "send_in_flight": 1})
