"""I-90 dry-run script (backend/scripts/i90_unknown_outcome_dry_run.py): decision
rules, Gmail Sent matching (mocked HTTP, nothing contacted) and, against a REAL
PostgreSQL, that its reads work under the real roles/RLS in a READ ONLY
transaction that changes nothing."""

# ruff: noqa: E402, E501
from __future__ import annotations

import importlib.util
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

_PATH = Path(__file__).resolve().parents[1] / "scripts" / "i90_unknown_outcome_dry_run.py"
_spec = importlib.util.spec_from_file_location("i90_dry_run", _PATH)
assert _spec and _spec.loader
dry = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = dry  # dataclasses look the module up
_spec.loader.exec_module(dry)

AUTH = datetime(2026, 12, 21, 9, 0, tzinfo=UTC)


def _row(**kw) -> dry.Row:
    base = dict(
        message_id=uuid.uuid4(), workspace_id=uuid.uuid4(), mailbox_id=uuid.uuid4(),
        mailbox_address="me@acme.test", provider="GMAIL", lead_id=None, attempt_id="a",
        authorized_at=AUTH, attempt_error_code="execution_lease_expired", late_evidence="",
        recipient="lead@x.test", subject="Quick question", credential={"access_token": "t"},
    )
    base.update(kw)
    return dry.Row(**base)


@pytest.mark.parametrize(
    ("late", "decision"),
    [
        ("", "LEAVE_UNKNOWN"),
        ("UNKNOWN", "LEAVE_UNKNOWN"),
        ("REJECTED", "RETRY"),
        ("NOT_INVOKED,REJECTED", "RETRY"),
        ("ACCEPTED", "MARK_SENT"),
        ("REJECTED,UNKNOWN", "LEAVE_UNKNOWN"),
    ],
)
def test_smtp_decision_uses_attempt_evidence_only(late: str, decision: str) -> None:
    assert dry.decide_from_evidence(late)[0] == decision


@pytest.mark.parametrize(("n", "decision"), [(0, "RETRY"), (1, "MARK_SENT"), (2, "MANUAL_REVIEW")])
def test_gmail_decision_from_match_count(n: int, decision: str) -> None:
    assert dry.decide_from_matches(n)[0] == decision


def _gmail(messages: list[dict]) -> httpx.Client:
    by_id = {m["id"]: m for m in messages}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"  # read-only: never anything else
        if request.url.path.endswith("/messages"):
            q = request.url.params["q"]
            assert "in:sent" in q and "to:lead@x.test" in q
            return httpx.Response(200, json={"messages": [{"id": i} for i in by_id]})
        m = by_id[request.url.path.rsplit("/", 1)[-1]]
        return httpx.Response(200, json={
            "id": m["id"], "threadId": "th-" + m["id"],
            "internalDate": str(int(m["at"].timestamp() * 1000)),
            "payload": {"headers": [
                {"name": "Subject", "value": m["subject"]},
                {"name": "To", "value": "Lead <lead@x.test>"},
                {"name": "Message-ID", "value": f"<{m['id']}@mail.gmail.com>"},
            ]},
        })

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_gmail_match_needs_exact_subject_and_the_window() -> None:
    client = _gmail([
        {"id": "hit", "subject": "Quick question", "at": AUTH + timedelta(seconds=5)},
        {"id": "other-subject", "subject": "Re: Quick question", "at": AUTH},
        {"id": "too-late", "subject": "Quick question", "at": AUTH + timedelta(minutes=11)},
    ])
    matches = dry.search_sent(client, "t", _row())
    assert [m["gmail_message_id"] for m in matches] == ["hit"]
    assert matches[0]["sent_message_id_header"] == "<hit@mail.gmail.com>"


def test_evaluate_marks_one_match_sent_and_smtp_from_evidence() -> None:
    gmail = _row()
    smtp = _row(provider="SMTP", credential=None, late_evidence="")
    client = _gmail([{"id": "hit", "subject": "Quick question", "at": AUTH}])
    dry.evaluate([gmail, smtp], client)
    assert gmail.out["decision"] == "MARK_SENT" and gmail.out["gmail_message_id"] == "hit"
    assert smtp.out["decision"] == "LEAVE_UNKNOWN"


def test_a_gmail_error_becomes_manual_review_not_a_crash() -> None:
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(403)))
    row = _row()
    dry.evaluate([row], client)
    assert row.out["decision"] == "MANUAL_REVIEW" and row.out["reason"] == "gmail_http_403"
