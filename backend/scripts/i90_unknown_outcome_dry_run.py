"""I-90 dry run: did each UNKNOWN_OUTCOME message really go out? READ-ONLY.

Writes a CSV with a proposed decision per message and changes nothing:
- The database is read in one READ ONLY transaction that is rolled back, and it
  is closed before any network call.
- Gmail is only searched (users.messages.list/get, needs gmail.readonly). An
  expired access token is refreshed in memory only; it is never stored.

Gmail: Sent is searched for `to:<frozen_destination>` from 2 minutes before to
10 minutes after authorization, then the Subject is compared exactly.
  1 match -> MARK_SENT, 0 -> RETRY (not in Sent), >1 -> MANUAL_REVIEW.
SMTP/other: decided from attempt evidence only (no Sent folder to trust).
  A late REJECTED/NOT_INVOKED result -> RETRY, a late ACCEPTED -> MARK_SENT,
  anything else -> LEAVE_UNKNOWN (sending cannot be ruled out: never resend).

Run inside a worker container (it has the production env):
  python /app/backend/scripts/i90_unknown_outcome_dry_run.py --out /tmp/i90.csv
"""

from __future__ import annotations

import argparse
import csv
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.header import decode_header, make_header
from typing import Any
from uuid import UUID

import httpx
from sqlalchemy import text

GMAIL_API = "https://gmail.googleapis.com/gmail/v1/users/me"
# Same as sending.service.AUTHORIZATION_WINDOW_SECONDS.
AUTHORIZATION_WINDOW = timedelta(seconds=30)
BEFORE = timedelta(minutes=2)
AFTER = timedelta(minutes=10)
DEFAULT_SINCE = "2026-12-21T05:00:00+00:00"

COLUMNS = [
    "message_id", "workspace_id", "mailbox_id", "mailbox_address", "provider",
    "lead_id", "attempt_id", "authorized_at", "attempt_error_code",
    "late_evidence", "match_count", "gmail_message_id", "gmail_thread_id",
    "sent_message_id_header", "sent_at", "decision", "reason",
]


@dataclass
class Row:
    message_id: UUID
    workspace_id: UUID
    mailbox_id: UUID
    mailbox_address: str
    provider: str
    lead_id: str | None
    attempt_id: str | None
    authorized_at: datetime | None
    attempt_error_code: str | None
    late_evidence: str  # comma-joined classifications, "" when none
    recipient: str
    subject: str
    credential: dict[str, Any] | None = None
    credential_expires_at: datetime | None = None
    out: dict[str, Any] = field(default_factory=dict)


def decide_from_evidence(late_evidence: str) -> tuple[str, str]:
    """SMTP/other providers: only what the worker itself recorded counts."""
    seen = set(filter(None, late_evidence.split(",")))
    if "ACCEPTED" in seen:
        return "MARK_SENT", "late provider result was ACCEPTED"
    if seen and seen <= {"REJECTED", "NOT_INVOKED"}:
        return "RETRY", f"late provider result {sorted(seen)} proves it was not sent"
    if seen:
        return "LEAVE_UNKNOWN", f"late provider result {sorted(seen)} is ambiguous"
    return "LEAVE_UNKNOWN", "no provider result recorded; sending cannot be ruled out"


def decide_from_matches(match_count: int) -> tuple[str, str]:
    if match_count == 1:
        return "MARK_SENT", "exactly one matching message in Sent"
    if match_count == 0:
        return "RETRY", "no matching message in Sent"
    return "MANUAL_REVIEW", f"{match_count} matching messages in Sent"


def _decoded(value: str) -> str:
    try:
        return str(make_header(decode_header(value))).strip()
    except Exception:  # malformed encoded-word: compare the raw value
        return value.strip()


def search_sent(
    client: httpx.Client, access_token: str, row: Row
) -> list[dict[str, str]]:
    """Messages in Sent to the recipient, inside the window, with the same Subject."""
    assert row.authorized_at is not None
    start = row.authorized_at - BEFORE
    end = row.authorized_at + AFTER
    headers = {"Authorization": f"Bearer {access_token}"}
    query = (
        f"in:sent to:{row.recipient} "
        f"after:{int(start.timestamp())} before:{int(end.timestamp())}"
    )
    resp = client.get(
        f"{GMAIL_API}/messages", headers=headers, params={"q": query, "maxResults": 50}
    )
    resp.raise_for_status()
    matches: list[dict[str, str]] = []
    for item in resp.json().get("messages", []):
        detail = client.get(
            f"{GMAIL_API}/messages/{item['id']}",
            headers=headers,
            params={
                "format": "metadata",
                "metadataHeaders": ["Subject", "To", "Message-ID"],
            },
        )
        detail.raise_for_status()
        data = detail.json()
        hdrs = {
            str(h.get("name", "")).lower(): str(h.get("value", ""))
            for h in data.get("payload", {}).get("headers", [])
        }
        sent_at = datetime.fromtimestamp(int(data.get("internalDate", 0)) / 1000, UTC)
        if (
            _decoded(hdrs.get("subject", "")) == row.subject.strip()
            and row.recipient.lower() in hdrs.get("to", "").lower()
            and start <= sent_at <= end
        ):
            matches.append(
                {
                    "gmail_message_id": str(data.get("id", "")),
                    "gmail_thread_id": str(data.get("threadId", "")),
                    "sent_message_id_header": hdrs.get("message-id", ""),
                    "sent_at": sent_at.isoformat(),
                }
            )
    return matches


def load_rows(session: Any, since: datetime) -> list[Row]:
    """All reads, in one READ ONLY transaction (the caller rolls it back)."""
    from app.core.crypto import decrypt_credentials
    from app.modules.sending.repository import _safe_set_role, _safe_set_workspace

    session.execute(text("SET TRANSACTION READ ONLY"))
    # Discovery across workspaces as app_scheduler (as reconciliation does).
    _safe_set_role(session, "app_scheduler")
    _safe_set_workspace(session, None)
    found = session.execute(
        text(
            """
            SELECT m.workspace_id, m.id AS message_id
            FROM public.messages m
            JOIN public.message_attempts a
              ON a.workspace_id = m.workspace_id AND a.message_id = m.id
             AND a.evidence_state = 'UNKNOWN'
            WHERE m.status = 'UNKNOWN_OUTCOME'
              AND a.authorization_deadline >= :since
            ORDER BY a.authorization_deadline
            """
        ),
        {"since": since},
    ).mappings().all()

    rows: list[Row] = []
    for f in found:
        ws = UUID(str(f["workspace_id"]))
        _safe_set_role(session, "app_worker_send")
        _safe_set_workspace(session, ws)
        r = session.execute(
            text(
                """
                SELECT m.id, m.mailbox_id, m.frozen_destination, m.content_subject,
                       e.lead_id, mb.original_address, mb.provider,
                       mb.current_connection_generation AS gen,
                       a.id AS attempt_id, a.authorization_deadline, a.error_code,
                       (SELECT string_agg(DISTINCT ev.classification, ',')
                          FROM public.attempt_evidence ev
                         WHERE ev.workspace_id = a.workspace_id
                           AND ev.attempt_id = a.id
                           AND ev.source_kind = 'late_provider_result') AS late
                FROM public.messages m
                JOIN public.mailboxes mb
                  ON mb.workspace_id = m.workspace_id AND mb.id = m.mailbox_id
                LEFT JOIN public.campaign_enrollments e
                  ON e.workspace_id = m.workspace_id AND e.id = m.enrollment_id
                JOIN public.message_attempts a
                  ON a.workspace_id = m.workspace_id AND a.message_id = m.id
                 AND a.evidence_state = 'UNKNOWN'
                WHERE m.workspace_id = :ws AND m.id = :mid
                """
            ),
            {"ws": str(ws), "mid": str(f["message_id"])},
        ).mappings().first()
        if r is None:
            continue
        row = Row(
            message_id=UUID(str(r["id"])),
            workspace_id=ws,
            mailbox_id=UUID(str(r["mailbox_id"])),
            mailbox_address=str(r["original_address"]),
            provider=str(r["provider"]),
            lead_id=str(r["lead_id"]) if r["lead_id"] else None,
            attempt_id=str(r["attempt_id"]),
            authorized_at=(
                r["authorization_deadline"] - AUTHORIZATION_WINDOW
                if r["authorization_deadline"]
                else None
            ),
            attempt_error_code=r["error_code"],
            late_evidence=str(r["late"] or ""),
            recipient=str(r["frozen_destination"] or ""),
            subject=str(r["content_subject"] or ""),
        )
        if row.provider == "GMAIL":
            conn = session.execute(
                text(
                    """
                    SELECT credential_ciphertext, encryption_key_id, nonce, expires_at
                    FROM public.mailbox_connections
                    WHERE workspace_id = :ws AND mailbox_id = :mb
                      AND generation = :gen AND destroyed_at IS NULL
                    """
                ),
                {"ws": str(ws), "mb": str(row.mailbox_id), "gen": r["gen"]},
            ).mappings().first()
            if conn and conn["credential_ciphertext"]:
                row.credential = dict(
                    decrypt_credentials(
                        conn["credential_ciphertext"], conn["nonce"], ws,
                        row.mailbox_id, row.provider, conn["encryption_key_id"],
                    )
                )
                row.credential_expires_at = conn["expires_at"]
        rows.append(row)
    return rows


def _access_token(row: Row, cache: dict[UUID, str]) -> str:
    """The stored token, or a fresh one held in memory only (never persisted)."""
    if row.mailbox_id in cache:
        return cache[row.mailbox_id]
    assert row.credential is not None
    token = str(row.credential.get("access_token") or "")
    expires = row.credential_expires_at
    if not token or (expires and expires <= datetime.now(UTC) + timedelta(minutes=2)):
        from app.modules.mailboxes.providers.registry import ProviderRegistry

        token = ProviderRegistry.get("GMAIL").refresh_token(
            str(row.credential["refresh_token"])
        ).access_token
    cache[row.mailbox_id] = token
    return token


def evaluate(rows: list[Row], client: httpx.Client) -> None:
    tokens: dict[UUID, str] = {}
    for row in rows:
        out = row.out
        out["match_count"] = ""
        if row.provider != "GMAIL":
            out["decision"], out["reason"] = decide_from_evidence(row.late_evidence)
            continue
        if row.credential is None or row.authorized_at is None or not row.recipient:
            out["decision"] = "MANUAL_REVIEW"
            out["reason"] = "no usable credential, recipient or authorization time"
            continue
        try:
            matches = search_sent(client, _access_token(row, tokens), row)
        except httpx.HTTPStatusError as exc:
            out["decision"] = "MANUAL_REVIEW"
            out["reason"] = f"gmail_http_{exc.response.status_code}"
            continue
        except Exception as exc:  # token refresh or network: keep going
            out["decision"] = "MANUAL_REVIEW"
            out["reason"] = f"lookup_failed:{type(exc).__name__}"
            continue
        out["match_count"] = len(matches)
        out["decision"], out["reason"] = decide_from_matches(len(matches))
        if len(matches) == 1:
            out.update(matches[0])


def write_csv(rows: list[Row], path: str) -> None:
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=COLUMNS, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(
                {
                    "message_id": row.message_id,
                    "workspace_id": row.workspace_id,
                    "mailbox_id": row.mailbox_id,
                    "mailbox_address": row.mailbox_address,
                    "provider": row.provider,
                    "lead_id": row.lead_id or "",
                    "attempt_id": row.attempt_id or "",
                    "authorized_at": (
                        row.authorized_at.isoformat() if row.authorized_at else ""
                    ),
                    "attempt_error_code": row.attempt_error_code or "",
                    "late_evidence": row.late_evidence,
                    **row.out,
                }
            )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--since", default=DEFAULT_SINCE, help="ISO time (UTC)")
    parser.add_argument("--out", default="/tmp/i90_unknown_outcome.csv")
    args = parser.parse_args(argv)

    from app.core.config import Settings
    from app.db.session import make_session_factory

    since = datetime.fromisoformat(args.since)
    session = make_session_factory(Settings.current())()
    try:
        rows = load_rows(session, since)
    finally:
        session.rollback()  # read-only: nothing to keep
        session.close()  # no DB connection is held during the Gmail calls

    with httpx.Client(timeout=httpx.Timeout(15.0)) as client:
        evaluate(rows, client)
    write_csv(rows, args.out)

    summary: dict[str, int] = {}
    for row in rows:
        key = f"{row.provider}:{row.out.get('decision')}"
        summary[key] = summary.get(key, 0) + 1
    print(f"{len(rows)} UNKNOWN_OUTCOME messages since {since.isoformat()}")
    for key in sorted(summary):
        print(f"  {key}: {summary[key]}")
    print(f"CSV: {args.out} (nothing was changed)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
