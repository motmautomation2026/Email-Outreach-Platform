"""CSV export of Campaign -> Activity (I-117).

One row per sent email of the campaign, or one per lead that got one. Replied, bounced,
opened and unsubscribed mean what they mean everywhere else (metrics.py,
docs/product/METRICS.md).
"""

from __future__ import annotations

import csv
import io
import re
import tempfile
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from itertools import groupby
from typing import IO, Any
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.api.deps import WorkspaceContext
from app.core.audit import record_user_audit
from app.core.config import Settings
from app.core.errors import AppError
from app.modules.analytics.activity import (
    CAMPAIGN_FROM,
    CAMPAIGN_TIMEZONE,
    FEED_SQL,
    feed_filters,
)
from app.modules.analytics.metrics import (
    IS_HUMAN,
    MATCHED_REPLIES,
    workspace_timezone,
)
from app.modules.analytics.schemas import (
    ActivityExportFormat,
    CampaignActivityStatus,
    CampaignActivityType,
)
from app.modules.campaigns.step_number import EMAIL_STEP_NUMBER
from app.modules.leads.normalization import spaced_phone
from app.modules.safety.bounce_reasons import describe_bounce
from app.modules.sending.gates import ERASED_DOMAIN
from app.modules.tracking.pixel import open_tracking_ready

FETCH_ROWS = 2000  # per round trip
MEMORY_BYTES = 1_000_000  # a larger file goes to disk
_CHUNK_BYTES = 64 * 1024

_LEAD_COLUMNS = (
    "Lead Email",
    "First Name",
    "Last Name",
    "Company",
    "Job Title",
    "Phone",
)
_LEAD_STATES = {"ACTIVE": "Active", "COMPLETED": "Finished", "FAILED": "Failed"}
_STOP_REASONS = {
    "REPLIED": "Stopped: replied",
    "UNSUBSCRIBED": "Stopped: unsubscribed",
    "HARD_BOUNCE": "Stopped: bounced",
    "BOUNCE_RECIPIENT_UNCLEAR": "Stopped: bounce, recipient unclear",
    "COMPLAINT": "Stopped: reported as spam",
    "REMOVED": "Removed from campaign",
    "ERASED": "Deleted",
}

_CAMPAIGN_SQL = f"""
    SELECT c.name, {CAMPAIGN_TIMEZONE} AS timezone,
           (SELECT count(*) FROM public.sequence_steps st
            WHERE st.workspace_id = c.workspace_id AND st.kind = 'EMAIL'
              AND st.sequence_id =
                  COALESCE(c.activated_sequence_id, c.draft_sequence_id)
           ) AS steps
    {CAMPAIGN_FROM}
"""

# An unsubscribe or complaint names the lead, not an email: it belongs to the last email
# sent before it, or to the lead's first sent one when none was.
_ROWS_SQL = f"""
    WITH steps AS MATERIALIZED (
        SELECT st.id, st.email_subject, {EMAIL_STEP_NUMBER} AS number
        FROM public.sequence_steps st
        WHERE workspace_id = :ws AND campaign_id = :cid AND kind = 'EMAIL'
    ), replies AS (
        SELECT l.outbound_message_id AS message_id,
               min(im.received_at) FILTER (WHERE {IS_HUMAN}) AS replied_at,
               bool_or(im.classification = 'OUT_OF_OFFICE') AS out_of_office
        FROM {MATCHED_REPLIES}
        WHERE l.workspace_id = :ws AND l.campaign_id = :cid
          AND l.enrollment_id IS NOT NULL
        GROUP BY l.outbound_message_id
    ), outcomes AS (
        SELECT ro.id, ro.kind, ro.occurred_at, last_email.id AS message_id
        FROM public.recipient_outcomes ro
        JOIN public.campaign_enrollments e
          ON e.workspace_id = ro.workspace_id AND e.id = ro.enrollment_id
        CROSS JOIN LATERAL (
            SELECT m.id
            FROM public.messages m
            WHERE m.workspace_id = :ws AND m.enrollment_id = e.id
              AND m.purpose = 'CAMPAIGN' AND m.status = 'SENT'
            ORDER BY CASE WHEN m.accepted_at <= ro.occurred_at
                     THEN m.accepted_at END DESC NULLS LAST, m.created_at, m.id
            LIMIT 1
        ) last_email
        WHERE ro.workspace_id = :ws AND e.campaign_id = :cid
          AND ro.kind IN ('UNSUBSCRIBED', 'COMPLAINT')
    ), unsubscribes AS (
        SELECT message_id, min(occurred_at) AS unsubscribed_at
        FROM outcomes WHERE kind = 'UNSUBSCRIBED' GROUP BY message_id
    )
    {{matching}}
    SELECT m.enrollment_id, st.number AS step, m.accepted_at,
           COALESCE(m.content_subject, st.email_subject) AS subject,
           COALESCE(m.frozen_sender_address, mb.original_address) AS sender,
           e.frozen_destination AS email, e.state AS lead_state, e.stop_reason,
           (l.erased_at IS NOT NULL OR e.frozen_destination LIKE :erased) AS erased,
           l.first_name, l.last_name, l.company, l.title, l.phone,
           o.qualified_at AS opened_at, o.qualified_count AS open_count,
           b.first_occurred_at AS bounced_at, b.bounce_type, b.bounce_code,
           b.detail AS bounce_detail,
           r.message_id IS NOT NULL AS answered, r.replied_at, r.out_of_office,
           u.unsubscribed_at
    FROM public.messages m
    JOIN public.campaign_enrollments e
      ON e.workspace_id = m.workspace_id AND e.id = m.enrollment_id
    JOIN public.leads l ON l.workspace_id = e.workspace_id AND l.id = e.lead_id
    JOIN steps st ON st.id = m.step_id
    LEFT JOIN public.mailboxes mb
      ON mb.workspace_id = m.workspace_id AND mb.id = m.mailbox_id
    LEFT JOIN public.message_events o
      ON o.workspace_id = m.workspace_id AND o.message_id = m.id AND o.kind = 'OPENED'
     AND o.qualified_at IS NOT NULL
    LEFT JOIN public.message_events b
      ON b.workspace_id = m.workspace_id AND b.message_id = m.id AND b.kind = 'BOUNCED'
    LEFT JOIN replies r ON r.message_id = m.id
    LEFT JOIN unsubscribes u ON u.message_id = m.id
    WHERE m.workspace_id = :ws AND m.campaign_id = :cid AND m.purpose = 'CAMPAIGN'
      AND m.status = 'SENT'
      {{only}}
    ORDER BY erased, lower(e.frozen_destination), e.id, st.number
"""

# The emails with something in the activity list under the current filters.
_MATCHING = f"""
    , matching AS (
        SELECT COALESCE(CAST(feed.message_id AS uuid), oc.message_id) AS message_id
        FROM ({FEED_SQL}) feed
        LEFT JOIN outcomes oc ON feed.message_id IS NULL
         AND oc.id = CAST(split_part(feed.row_key, ':', 2) AS uuid)
        WHERE {{where}}
    )
"""
_ONLY = {
    ActivityExportFormat.PER_STEP: "AND m.id IN (SELECT message_id FROM matching)",
    # Every sent step of a lead with a match: a summary of some of them would mislead.
    ActivityExportFormat.PER_LEAD: """AND m.enrollment_id IN (
          SELECT mm.enrollment_id FROM public.messages mm
          WHERE mm.workspace_id = :ws AND mm.status = 'SENT'
            AND mm.id IN (SELECT message_id FROM matching))""",
}

# Digits only: Excel would drop the leading zero, or show 12 and more as 9.19E+11
_NUMBER_LIKE_TEXT = re.compile(r"0\d+|\d{12,}")


# A spaced phone number (spaced_phone): text to a spreadsheet, not a formula.
_SPACED_PHONE = re.compile(r"\+\d+(?: \d+)+(?: ext \d+)?")


def cell(value: object) -> str:
    """One CSV value that a spreadsheet shows as it is and never runs as a formula."""
    out = "" if value is None else str(value)
    if _SPACED_PHONE.fullmatch(out):
        return out
    if out.startswith(("=", "+", "-", "@", "\t", "\r", "\n")):
        return "'" + out
    return "'" + out if _NUMBER_LIKE_TEXT.fullmatch(out) else out


def timezone_label(timezone: str) -> str:
    """The abbreviation if it is the same all year and is one, else the full name."""
    zone = ZoneInfo(timezone)
    names = {datetime(2026, month, 1, tzinfo=zone).tzname() or "" for month in (1, 7)}
    name = names.pop()
    return name if not names and name.isalpha() else timezone


def export_filename(campaign: str, day: date) -> str:
    safe = "".join(
        ch if ch.isprintable() and ch not in '\\/:*?"<>|' else " " for ch in campaign
    )
    name = " ".join(safe.split()).strip(" .")[:100].strip(" .") or "Campaign"
    return f"{name} - Activity - {day:%Y-%m-%d}.csv"


@dataclass
class ActivityExport:
    file: IO[bytes]
    filename: str
    rows: int

    def chunks(self) -> Iterator[bytes]:
        with self.file:
            self.file.seek(0)
            while chunk := self.file.read(_CHUNK_BYTES):
                yield chunk


@dataclass(frozen=True)
class _Campaign:
    name: str
    zone: ZoneInfo
    opens_tracked: bool

    def time(self, value: datetime | None) -> str:
        return value.astimezone(self.zone).strftime("%Y-%m-%d %H:%M") if value else ""


def _status(row: Mapping[str, Any]) -> str:
    """Of a sent email: the most important thing that happened to it."""
    if row["replied_at"]:
        return "Replied"
    if row["bounce_type"] == "HARD":
        return "Bounced"
    if row["unsubscribed_at"]:
        return "Unsubscribed"
    return "Opened" if row["opened_at"] else "Sent"


def _lead(row: Mapping[str, Any]) -> list[Any]:
    if row["erased"]:
        return ["Deleted lead", *[""] * (len(_LEAD_COLUMNS) - 1)]
    return [
        *(row[k] for k in ("email", "first_name", "last_name", "company", "title")),
        spaced_phone(row["phone"], Settings.current().leads_default_phone_region),
    ]


def _lead_state(row: Mapping[str, Any]) -> str:
    stop = row["stop_reason"]
    return (
        _STOP_REASONS.get(stop, "Stopped") if stop else _LEAD_STATES[row["lead_state"]]
    )


def _yes(happened: Any) -> str:
    return "Yes" if happened else "No"


def _per_step(campaign: _Campaign, rows: Iterable[Any]) -> Iterator[list[Any]]:
    label = timezone_label(campaign.zone.key)
    yield [
        "Campaign",
        "Step",
        "Step Subject",
        *_LEAD_COLUMNS,
        "Sender Mailbox",
        "Status",
        f"Sent At ({label})",
        "Opened",
        f"First Opened At ({label})",
        "Open Count",
        "Replied",
        f"Replied At ({label})",
        "Reply Type",
        "Bounced",
        f"Bounced At ({label})",
        "Bounce Type",
        "Bounce Reason",
        "Unsubscribed",
        f"Unsubscribed At ({label})",
        "Lead Campaign Status",
    ]
    for row in rows:
        opened = row["opened_at"]
        bounced = row["bounce_type"] == "HARD"
        reply_type = ""
        if row["replied_at"]:
            reply_type = "Human"
        elif row["answered"]:
            reply_type = "Out of office" if row["out_of_office"] else "Automatic"
        yield [
            campaign.name,
            f"Step {row['step']}",
            None if row["erased"] else row["subject"],
            *_lead(row),
            row["sender"],
            _status(row),
            campaign.time(row["accepted_at"]),
            _yes(opened) if opened or campaign.opens_tracked else None,
            campaign.time(opened),
            row["open_count"] or (0 if campaign.opens_tracked else None),
            _yes(row["replied_at"]),
            campaign.time(row["replied_at"]),
            reply_type,
            _yes(bounced),
            campaign.time(row["bounced_at"] if bounced else None),
            (row["bounce_type"] or "").capitalize(),
            describe_bounce(
                row["bounce_type"], row["bounce_code"], row["bounce_detail"]
            )
            if row["bounce_type"]
            else "",
            _yes(row["unsubscribed_at"]),
            campaign.time(row["unsubscribed_at"]),
            _lead_state(row),
        ]


def _per_lead(
    campaign: _Campaign, steps: int, rows: Iterable[Any]
) -> Iterator[list[Any]]:
    yield [
        "Campaign",
        *_LEAD_COLUMNS,
        "Sender Mailbox",
        *(f"Step {n} Status" for n in range(1, steps + 1)),
        "Replied",
        "Bounced",
        "Unsubscribed",
        "Lead Campaign Status",
    ]
    for _, emails in groupby(rows, key=lambda row: row["enrollment_id"]):
        lead = list(emails)
        status = {row["step"]: _status(row) for row in lead}
        yield [
            campaign.name,
            *_lead(lead[0]),
            lead[-1]["sender"],
            *(status.get(n) for n in range(1, steps + 1)),
            _yes(any(row["replied_at"] for row in lead)),
            _yes(any(row["bounce_type"] == "HARD" for row in lead)),
            _yes(any(row["unsubscribed_at"] for row in lead)),
            _lead_state(lead[0]),
        ]


class CampaignActivityExportService:
    def __init__(self, session: Session) -> None:
        self.session = session

    def export(
        self,
        context: WorkspaceContext,
        campaign_id: UUID,
        *,
        format: ActivityExportFormat = ActivityExportFormat.PER_STEP,
        activity_type: CampaignActivityType | None = None,
        status: CampaignActivityStatus | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        q: str | None = None,
    ) -> ActivityExport:
        """Read in batches into a temporary file, sent afterwards: a failed read
        is an error message instead of half a file, and a slow download does not keep
        one of the few database connections."""
        ids = {"ws": str(context.workspace_id), "cid": str(campaign_id)}
        found = self.session.execute(text(_CAMPAIGN_SQL), ids).mappings().first()
        if found is None:
            raise AppError("not_found", "Campaign not found", status_code=404)
        campaign = _Campaign(
            name=found["name"],
            zone=ZoneInfo(workspace_timezone(found["timezone"])),
            opens_tracked=open_tracking_ready(Settings.current()),
        )
        filters, params = feed_filters(
            status=status,
            start_date=start_date,
            end_date=end_date,
            q=q,
            timezone=campaign.zone.key,
        )
        if activity_type is not None:
            filters.append("feed.kind = :kind")
            params["kind"] = activity_type.value
        sql = _ROWS_SQL.format(
            matching=_MATCHING.format(where=" AND ".join(filters)) if filters else "",
            only=_ONLY[format] if filters else "",
        )
        rows = self.session.execute(
            text(sql),
            {**params, **ids, "erased": f"%{ERASED_DOMAIN}"},
            execution_options={"yield_per": FETCH_ROWS},
        ).mappings()
        lines = (
            _per_step(campaign, rows)
            if format is ActivityExportFormat.PER_STEP
            else _per_lead(campaign, found["steps"], rows)
        )

        file = tempfile.SpooledTemporaryFile(max_size=MEMORY_BYTES)  # noqa: SIM115
        try:
            # The byte order mark tells Excel that this is UTF-8.
            out = io.TextIOWrapper(file, encoding="utf-8-sig", newline="")
            writer = csv.writer(out)
            count = -1  # the header
            for line in lines:
                writer.writerow([cell(value) for value in line])
                count += 1
            out.flush()
            out.detach()
            record_user_audit(
                self.session,
                context,
                action="campaign.activity_exported",
                target_type="campaign",
                target_id=campaign_id,
                after_state={"rows": count, "format": format.value},
            )
            self.session.commit()
        except BaseException:
            file.close()
            raise
        today = datetime.now(UTC).astimezone(campaign.zone).date()
        return ActivityExport(file, export_filename(campaign.name, today), count)
