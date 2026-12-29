"""I-118: an import that updated leads asks for their unsent emails to be refreshed."""

from __future__ import annotations

import uuid

import workers.imports as imports_worker


def test_updated_leads_are_queued_and_a_lost_publish_does_not_fail(monkeypatch) -> None:
    sent: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        imports_worker.celery_app,
        "send_task",
        lambda name, kwargs, queue: sent.append((name, kwargs)),
    )
    lead = uuid.uuid4()
    imports_worker._refresh_unsent_emails("ws", [])
    assert sent == []
    imports_worker._refresh_unsent_emails("ws", [lead])
    assert sent == [
        (
            "campaigns.refresh_lead_data",
            {"workspace_id": "ws", "lead_ids": [str(lead)], "trigger": "lead_change"},
        )
    ]

    def broken(*_args, **_kwargs):
        raise ConnectionError("broker down")

    monkeypatch.setattr(imports_worker.celery_app, "send_task", broken)
    imports_worker._refresh_unsent_emails("ws", [lead])
