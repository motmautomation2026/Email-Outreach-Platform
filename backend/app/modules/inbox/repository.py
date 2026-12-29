from __future__ import annotations

import base64
import json
import logging
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import RowMapping, text
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.db.read_together import read_together, scope_statement
from app.modules.analytics.metrics import (
    CONVERSATION_IS_AUTO,
    CONVERSATION_IS_REPLY,
    HAS_UNREAD_REPLY,
    IS_HUMAN,
    MATCHED_REPLIES,
    count_unread_replies,
)
from app.modules.campaigns.step_number import EMAIL_STEP_NUMBER
from app.modules.inbox.schemas import (
    ConversationDetail,
    ConversationFilter,
    ConversationListItem,
    ConversationPage,
    InboxTab,
    InboxTabCount,
    MailboxSyncStatusItem,
    MessageDirection,
    MessageThreadItem,
)
from app.modules.mailboxes.providers.message_builder import sql_normalized_message_id
from app.modules.templates.sanitizer import sanitize_html_preview

logger = logging.getLogger(__name__)


def _safe_set_role(session: Session, role_name: str) -> None:
    bind = session.get_bind()
    if bind and getattr(bind.dialect, "name", "") != "sqlite":
        session.execute(text(f"RESET ROLE; SET LOCAL ROLE {role_name}"))


def _safe_set_workspace(session: Session, workspace_id: UUID | None) -> None:
    bind = session.get_bind()
    if bind and getattr(bind.dialect, "name", "") != "sqlite":
        if workspace_id is not None:
            session.execute(
                text("SELECT set_config('app.workspace_id', :ws, true)"),
                {"ws": str(workspace_id)},
            )
        else:
            session.execute(text("SELECT set_config('app.workspace_id', '', true)"))


def encode_inbox_cursor(latest_activity_at: datetime, conv_id: UUID) -> str:
    """Encode (latest_activity_at, id) into an opaque URL-safe base64 cursor."""
    ts_str = latest_activity_at.isoformat()
    payload = json.dumps({"t": ts_str, "id": str(conv_id)}, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def decode_inbox_cursor(cursor: str | None) -> tuple[datetime, UUID] | None:
    """Decode opaque cursor into (latest_activity_at, conversation_id)."""
    if not cursor:
        return None
    try:
        padded = cursor + ("=" * (-len(cursor) % 4))
        raw = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
        ts = datetime.fromisoformat(raw["t"])
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=UTC)
        conv_id = UUID(str(raw["id"]))
        return ts, conv_id
    except Exception as exc:
        raise AppError("validation_error", "Cursor is invalid", status_code=422) from exc


def _safe_parse_json(val: Any) -> dict[str, Any]:
    if isinstance(val, dict):
        return val
    if isinstance(val, str):
        try:
            return json.loads(val)
        except Exception:
            return {}
    return {}


def _cc_list(value: Any) -> list[str]:
    """messages.cc_addresses: a Postgres array (a list); NULL in SQLite tests."""
    return [str(a) for a in value] if isinstance(value, list) else []


def _address(entry: Any) -> str:
    """Address of a stored participant. The reply pipeline stores
    {"address": ..., "name": ...}; older fixtures used "email"."""
    if isinstance(entry, dict):
        return str(entry.get("address") or entry.get("email") or "")
    if isinstance(entry, str):
        return entry
    return ""


# The campaign of a conversation is never written to conversations, so it is
# derived from the confirmed outreach links of its inbound messages.
_CONVERSATION_CAMPAIGN = (
    "COALESCE(c.campaign_summary_id, ("
    "SELECT l.campaign_id FROM public.inbound_outreach_links l "
    "JOIN public.inbound_messages lim "
    "ON lim.workspace_id = l.workspace_id AND lim.id = l.inbound_message_id "
    "WHERE l.workspace_id = c.workspace_id AND lim.conversation_id = c.id "
    "AND l.status = 'CONFIRMED' ORDER BY l.matched_at DESC LIMIT 1))"
)


def _in_list(
    workspace_id: UUID, conversation_ids: Sequence[UUID]
) -> tuple[str, dict[str, str]]:
    """Placeholders for an IN list, and the parameters with the workspace's."""
    ids = {f"c{i}": str(cid) for i, cid in enumerate(conversation_ids)}
    return ", ".join(f":{name}" for name in ids), {"ws": str(workspace_id), **ids}


def _quotes_our_message(inbound: str, *, sqlite: bool, purpose: str | None = None) -> str:
    """SQL: the inbound row `inbound` names, in In-Reply-To or References, an
    email this mailbox sent (optionally only of one purpose). The same
    Message-ID evidence reply matching uses, compared case- and bracket-free."""
    norm = sql_normalized_message_id("om.rfc_message_id", sqlite=sqlite)
    find = "INSTR" if sqlite else "STRPOS"
    purpose_sql = f" AND om.purpose = '{purpose}'" if purpose else ""
    return (
        f"(({inbound}.in_reply_to IS NOT NULL OR {inbound}.references_header IS NOT NULL) "
        "AND EXISTS (SELECT 1 FROM public.messages om "
        f"WHERE om.workspace_id = {inbound}.workspace_id AND om.mailbox_id = {inbound}.mailbox_id "
        f"AND om.rfc_message_id IS NOT NULL AND {norm} <> ''{purpose_sql} "
        f"AND ({find}(LOWER(COALESCE({inbound}.in_reply_to, '')), {norm}) > 0 "
        f"OR {find}(LOWER(COALESCE({inbound}.references_header, '')), {norm}) > 0)))"
    )


# The inbox is for replies to our outreach, not a mirror of the mailbox: a
# conversation is listed, and a message shown, only if it answers an email Outly
# sent (MATCHED). Rows from before I-110 that do not are never read here.
_IS_REPLY_CONVERSATION = (
    "EXISTS (SELECT 1 FROM public.inbound_messages rim "
    "WHERE rim.workspace_id = c.workspace_id AND rim.conversation_id = c.id "
    "AND rim.association_status = 'MATCHED')"
)

# Conversations with no reply tied to a lead: answers to a Send-test email, or to
# several of our emails at once.
_IS_UNLINKED_CONVERSATION = (
    "NOT EXISTS (SELECT 1 FROM public.inbound_messages lm "
    "JOIN public.inbound_outreach_links ll "
    "ON ll.workspace_id = lm.workspace_id AND ll.inbound_message_id = lm.id "
    "WHERE lm.workspace_id = c.workspace_id AND lm.conversation_id = c.id "
    "AND lm.association_status = 'MATCHED' AND ll.status = 'CONFIRMED')"
)


class InboxRepository:
    """Repository for workspace-isolated unified inbox queries and conversation operations."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def _is_sqlite(self) -> bool:
        bind = self.session.get_bind()
        return bool(bind and getattr(bind.dialect, "name", "") == "sqlite")

    def _count_tabs(
        self, where_sql: str, params: dict[str, Any]
    ) -> dict[InboxTab, InboxTabCount]:
        """Conversations and leads per tab, for the list's filters. The leads are
        those of analytics: linked, matched answers, one lead counted once."""
        row = (
            self.session.execute(
                text(
                    f"""
                    WITH shown AS (
                        SELECT c.id, CASE WHEN {CONVERSATION_IS_REPLY} THEN 1 ELSE 0 END
                                         AS is_reply,
                               CASE WHEN {CONVERSATION_IS_AUTO} THEN 1 ELSE 0 END AS is_auto
                        FROM public.conversations c
                        WHERE {where_sql}
                    ),
                    answers AS (
                        SELECT e.lead_id, MAX(CASE WHEN {IS_HUMAN} THEN 1 ELSE 0 END)
                                   AS replied
                        FROM {MATCHED_REPLIES}
                        JOIN shown s ON s.id = im.conversation_id
                        JOIN public.campaign_enrollments e
                          ON e.workspace_id = l.workspace_id AND e.id = l.enrollment_id
                        WHERE l.workspace_id = :ws
                        GROUP BY e.lead_id
                    )
                    SELECT (SELECT COUNT(*) FROM shown) AS all_conversations,
                           (SELECT COALESCE(SUM(is_reply), 0) FROM shown) AS replies,
                           (SELECT COALESCE(SUM(is_auto), 0) FROM shown) AS auto,
                           (SELECT COUNT(*) FROM answers) AS all_leads,
                           (SELECT COALESCE(SUM(replied), 0) FROM answers) AS reply_leads
                    """
                ),
                params,
            )
            .mappings()
            .one()
        )
        leads, reply_leads = int(row["all_leads"]), int(row["reply_leads"])
        return {
            InboxTab.REPLIES: InboxTabCount(
                conversations=int(row["replies"]), leads=reply_leads
            ),
            InboxTab.AUTO: InboxTabCount(
                conversations=int(row["auto"]), leads=leads - reply_leads
            ),
            InboxTab.ALL: InboxTabCount(
                conversations=int(row["all_conversations"]), leads=leads
            ),
        }

    def list_conversations(
        self,
        *,
        workspace_id: UUID,
        tab: InboxTab = InboxTab.REPLIES,
        filter_mode: ConversationFilter = ConversationFilter.ALL,
        mailbox_id: UUID | None = None,
        campaign_id: UUID | None = None,
        search_query: str | None = None,
        cursor: str | None = None,
        limit: int = 25,
    ) -> ConversationPage:
        """Retrieve paginated conversations with server-side filters and search."""
        decoded_cursor = decode_inbox_cursor(cursor)

        where_clauses = ["c.workspace_id = :ws", _IS_REPLY_CONVERSATION]
        params: dict[str, Any] = {"ws": str(workspace_id)}

        # Filter mode
        if filter_mode == ConversationFilter.ARCHIVED:
            where_clauses.append("c.archived_at IS NOT NULL")
        else:
            where_clauses.append("c.archived_at IS NULL")

        if filter_mode in (ConversationFilter.UNREAD, ConversationFilter.READ):
            # A reply is unread as the badge counts it; an automatic answer, by date.
            wanted = "=" if filter_mode == ConversationFilter.UNREAD else "<>"
            where_clauses.append(
                f"(CASE WHEN {CONVERSATION_IS_REPLY} THEN {HAS_UNREAD_REPLY} "
                "ELSE c.read_at IS NULL OR c.read_at < c.latest_activity_at END) "
                f"{wanted} (1 = 1)"
            )
        elif filter_mode == ConversationFilter.UNLINKED:
            where_clauses.append(_IS_UNLINKED_CONVERSATION)
        elif filter_mode == ConversationFilter.REPLIED:
            where_clauses.append(
                """
                EXISTS (
                    SELECT 1 FROM public.inbound_messages im
                    WHERE im.workspace_id = c.workspace_id AND im.conversation_id = c.id
                      AND im.association_status = 'MATCHED'
                )
                """
            )

        # Mailbox filter
        if mailbox_id is not None:
            where_clauses.append("c.mailbox_id = :mbid")
            params["mbid"] = str(mailbox_id)

        # Campaign filter
        if campaign_id is not None:
            where_clauses.append(f"{_CONVERSATION_CAMPAIGN} = :campid")
            params["campid"] = str(campaign_id)

        # Search query
        if search_query and search_query.strip():
            sq = f"%{search_query.strip()}%"
            params["sq"] = sq
            where_clauses.append(
                f"""
                (
                    EXISTS (
                        SELECT 1 FROM public.inbound_messages im_s
                        WHERE im_s.workspace_id = c.workspace_id AND im_s.conversation_id = c.id
                          AND im_s.association_status = 'MATCHED'
                          AND (
                              im_s.subject LIKE :sq
                              OR CAST(im_s.participants AS TEXT) LIKE :sq
                              OR im_s.content_text LIKE :sq
                          )
                    )
                    OR EXISTS (
                        SELECT 1 FROM public.messages m_s
                        WHERE m_s.workspace_id = c.workspace_id AND m_s.conversation_id = c.id
                          AND (
                              m_s.content_subject LIKE :sq
                              OR m_s.frozen_destination LIKE :sq
                          )
                    )
                    OR EXISTS (
                        SELECT 1 FROM public.campaigns camp_s
                        WHERE camp_s.workspace_id = c.workspace_id AND camp_s.id = {_CONVERSATION_CAMPAIGN}
                          AND camp_s.name LIKE :sq
                    )
                )
                """
            )

        # The tabs' counts share every filter above, but not the tab or the page.
        count_sql, count_params = " AND ".join(where_clauses), dict(params)
        if tab == InboxTab.REPLIES:
            where_clauses.append(CONVERSATION_IS_REPLY)
        elif tab == InboxTab.AUTO:
            where_clauses.append(CONVERSATION_IS_AUTO)

        # Cursor pagination
        if decoded_cursor is not None:
            cursor_ts, cursor_id = decoded_cursor
            params["cursor_ts"] = cursor_ts
            params["cursor_id"] = str(cursor_id)
            where_clauses.append(
                "(c.latest_activity_at < :cursor_ts OR (c.latest_activity_at = :cursor_ts AND c.id < :cursor_id))"
            )

        where_sql = " AND ".join(where_clauses)
        params["fetch_limit"] = limit + 1

        sql = f"""
            SELECT c.id, c.workspace_id, c.mailbox_id,
                   {_CONVERSATION_CAMPAIGN} AS campaign_summary_id,
                   c.created_at, c.latest_activity_at, c.archived_at, c.read_at,
                   mb.original_address AS mailbox_address, mb.provider AS mailbox_provider,
                   camp.name AS campaign_name
            FROM public.conversations c
            LEFT JOIN public.mailboxes mb ON mb.workspace_id = c.workspace_id AND mb.id = c.mailbox_id
            LEFT JOIN public.campaigns camp ON camp.workspace_id = c.workspace_id AND camp.id = {_CONVERSATION_CAMPAIGN}
            WHERE {where_sql}
            ORDER BY c.latest_activity_at DESC, c.id DESC
            LIMIT :fetch_limit
        """

        rows, unread_count, tab_counts = read_together(
            self.session,
            lambda: self.session.execute(text(sql), params).mappings().all(),
            lambda: count_unread_replies(self.session, workspace_id),
            lambda: self._count_tabs(count_sql, count_params),
            scope=scope_statement("app_api", workspace_id),
        )

        has_more = len(rows) > limit
        page_rows = rows[:limit]
        previews = self._previews(workspace_id, [UUID(str(r["id"])) for r in page_rows])

        conv_items: list[ConversationListItem] = []
        for r in page_rows:
            cid = UUID(str(r["id"]))
            preview = previews[str(cid)]
            latest_act = r["latest_activity_at"]
            if isinstance(latest_act, str):
                latest_act = datetime.fromisoformat(latest_act)
            if latest_act.tzinfo is None:
                latest_act = latest_act.replace(tzinfo=UTC)

            read_at = r["read_at"]
            if read_at is not None:
                if isinstance(read_at, str):
                    read_at = datetime.fromisoformat(read_at)
                if read_at.tzinfo is None:
                    read_at = read_at.replace(tzinfo=UTC)

            archived_at = r["archived_at"]
            if archived_at is not None:
                if isinstance(archived_at, str):
                    archived_at = datetime.fromisoformat(archived_at)
                if archived_at.tzinfo is None:
                    archived_at = archived_at.replace(tzinfo=UTC)

            is_read = bool(read_at is not None and read_at >= latest_act)

            conv_items.append(
                ConversationListItem(
                    id=cid,
                    mailbox_id=UUID(str(r["mailbox_id"])),
                    mailbox_address=str(r["mailbox_address"] or ""),
                    mailbox_provider=str(r["mailbox_provider"] or ""),
                    campaign_id=UUID(str(r["campaign_summary_id"])) if r["campaign_summary_id"] else None,
                    campaign_name=str(r["campaign_name"]) if r["campaign_name"] else None,
                    subject=preview["subject"],
                    snippet=preview["snippet"],
                    latest_activity_at=latest_act,
                    is_read=is_read,
                    read_at=read_at,
                    archived_at=archived_at,
                    participant_email=preview["participant_email"],
                    participant_name=preview["participant_name"],
                    reply_status=preview["reply_status"],
                    message_count=preview["message_count"],
                    is_linked=preview["is_linked"],
                    is_test_reply=preview["is_test_reply"],
                )
            )

        next_cursor = None
        if has_more and conv_items:
            last_item = conv_items[-1]
            next_cursor = encode_inbox_cursor(last_item.latest_activity_at, last_item.id)

        return ConversationPage(
            items=conv_items,
            next_cursor=next_cursor,
            has_more=has_more,
            unread_count=unread_count,
            tab_counts=tab_counts,
        )

    def _link_tags(
        self, workspace_id: UUID, conversation_ids: Sequence[UUID]
    ) -> dict[str, dict[str, bool]]:
        """By conversation id. is_linked: some reply was matched to a lead's
        enrollment. is_test_reply: a reply quotes (or is linked to) a Send-test email."""
        placeholders, params = _in_list(workspace_id, conversation_ids)
        sqlite = self._is_sqlite()
        rows = self.session.execute(
            text(
                f"""
                SELECT tim.conversation_id,
                  MAX(CASE WHEN EXISTS (SELECT 1 FROM public.inbound_outreach_links cl
                                        WHERE cl.workspace_id = tim.workspace_id
                                          AND cl.inbound_message_id = tim.id
                                          AND cl.status = 'CONFIRMED')
                      THEN 1 ELSE 0 END) AS is_linked,
                  MAX(CASE WHEN {_quotes_our_message("tim", sqlite=sqlite, purpose="CONTROLLED_TEST")}
                        OR EXISTS (SELECT 1 FROM public.inbound_outreach_links tl
                                   JOIN public.messages tm
                                     ON tm.workspace_id = tl.workspace_id
                                    AND tm.id = tl.outbound_message_id
                                   WHERE tl.workspace_id = tim.workspace_id
                                     AND tl.inbound_message_id = tim.id
                                     AND tm.purpose = 'CONTROLLED_TEST')
                      THEN 1 ELSE 0 END) AS is_test_reply
                FROM public.inbound_messages tim
                WHERE tim.workspace_id = :ws AND tim.conversation_id IN ({placeholders})
                  AND tim.association_status = 'MATCHED'
                GROUP BY tim.conversation_id
                """
            ),
            params,
        ).mappings()
        found = {
            str(row["conversation_id"]): {
                "is_linked": bool(row["is_linked"]),
                "is_test_reply": bool(row["is_test_reply"]),
            }
            for row in rows
        }
        none = {"is_linked": False, "is_test_reply": False}
        return {str(cid): found.get(str(cid), none) for cid in conversation_ids}

    def _previews(
        self, workspace_id: UUID, conversation_ids: Sequence[UUID]
    ) -> dict[str, dict[str, Any]]:
        """By conversation id: latest message snippet, participant, and reply state
        for the list, plus its link tags. One query per kind of row, however many
        conversations are listed (I-108)."""
        if not conversation_ids:
            return {}
        placeholders, params = _in_list(workspace_id, conversation_ids)
        # The latest inbound message of each conversation, and how many it has
        inbound_sql = text(
            f"""
            SELECT * FROM (
              SELECT conversation_id, subject, content_text, participants, association_status,
                     COUNT(*) OVER (PARTITION BY conversation_id) AS total,
                     ROW_NUMBER() OVER (PARTITION BY conversation_id
                                        ORDER BY received_at DESC, id DESC) AS newest
              FROM public.inbound_messages
              WHERE workspace_id = :ws AND conversation_id IN ({placeholders})
                AND association_status = 'MATCHED'
            ) latest WHERE newest = 1
            """
        )
        # The same of the emails we sent: in the conversation, or answered by one of its replies
        outbound_sql = text(
            f"""
            WITH ours AS (
              SELECT conversation_id, id FROM public.messages
              WHERE workspace_id = :ws AND conversation_id IN ({placeholders})
              UNION
              SELECT im.conversation_id, l.outbound_message_id
              FROM public.inbound_messages im
              JOIN public.inbound_outreach_links l
                ON l.workspace_id = im.workspace_id AND l.inbound_message_id = im.id
              WHERE im.workspace_id = :ws AND im.conversation_id IN ({placeholders})
                AND im.association_status = 'MATCHED'
            )
            SELECT * FROM (
              SELECT ours.conversation_id, m.content_subject, m.frozen_destination,
                     m.frozen_sender_name,
                     COUNT(*) OVER (PARTITION BY ours.conversation_id) AS total,
                     ROW_NUMBER() OVER (PARTITION BY ours.conversation_id
                                        ORDER BY m.created_at DESC, m.id DESC) AS newest
              FROM ours
              JOIN public.messages m ON m.workspace_id = :ws AND m.id = ours.id
            ) latest WHERE newest = 1
            """
        )
        inbound_rows, outbound_rows, tags = read_together(
            self.session,
            lambda: self.session.execute(inbound_sql, params).mappings().all(),
            lambda: self.session.execute(outbound_sql, params).mappings().all(),
            lambda: self._link_tags(workspace_id, conversation_ids),
        )
        inbound = {str(row["conversation_id"]): row for row in inbound_rows}
        outbound = {str(row["conversation_id"]): row for row in outbound_rows}
        return {
            str(cid): {
                **self._preview(inbound.get(str(cid)), outbound.get(str(cid))),
                **tags[str(cid)],
            }
            for cid in conversation_ids
        }

    @staticmethod
    def _preview(
        inbound_row: RowMapping | None, outbound_row: RowMapping | None
    ) -> dict[str, Any]:
        total_count = max(1, sum(int(r["total"]) for r in (inbound_row, outbound_row) if r))

        subject = "No Subject"
        snippet = ""
        participant_email = ""
        participant_name: str | None = None
        reply_status = "NONE"

        if inbound_row:
            parts = _safe_parse_json(inbound_row["participants"])
            from_info = parts.get("from", {})
            participant_email = _address(from_info)
            if isinstance(from_info, dict):
                participant_name = from_info.get("name")

            subject = inbound_row["subject"] or "No Subject"
            text_val = inbound_row["content_text"] or ""
            snippet = (text_val[:120] + "...") if len(text_val) > 120 else text_val
            reply_status = str(inbound_row["association_status"] or "UNRESOLVED")
        elif outbound_row:
            subject = outbound_row["content_subject"] or "No Subject"
            snippet = subject
            participant_email = outbound_row["frozen_destination"] or ""
            participant_name = outbound_row["frozen_sender_name"]

        return {
            "subject": subject,
            "snippet": snippet.strip(),
            "participant_email": participant_email,
            "participant_name": participant_name,
            "reply_status": reply_status,
            "message_count": total_count,
        }

    def get_conversation(self, workspace_id: UUID, conversation_id: UUID) -> ConversationDetail | None:
        """Fetch single conversation with full message thread and metadata."""
        ids = {"ws": str(workspace_id), "cid": str(conversation_id)}

        conv_sql = text(
            f"""
            SELECT c.id, c.workspace_id, c.mailbox_id,
                   {_CONVERSATION_CAMPAIGN} AS campaign_summary_id,
                   c.created_at, c.latest_activity_at, c.archived_at, c.read_at,
                   mb.original_address AS mailbox_address, mb.provider AS mailbox_provider,
                   camp.name AS campaign_name
            FROM public.conversations c
            LEFT JOIN public.mailboxes mb ON mb.workspace_id = c.workspace_id AND mb.id = c.mailbox_id
            LEFT JOIN public.campaigns camp ON camp.workspace_id = c.workspace_id AND camp.id = {_CONVERSATION_CAMPAIGN}
            WHERE c.workspace_id = :ws AND c.id = :cid AND {_IS_REPLY_CONVERSATION}
            """
        )
        # Inbound messages
        inbound_sql = text(
            f"""
            SELECT im.id, im.mailbox_id, im.conversation_id, im.rfc_message_id,
                   im.participants, im.subject, im.content_text, im.received_at,
                   im.direction, im.association_status, im.classification,
                   (SELECT {EMAIL_STEP_NUMBER}
                      FROM public.inbound_outreach_links l
                      JOIN public.messages om
                        ON om.workspace_id = l.workspace_id AND om.id = l.outbound_message_id
                      JOIN public.sequence_steps st
                        ON st.workspace_id = om.workspace_id AND st.id = om.step_id
                     WHERE l.workspace_id = im.workspace_id AND l.inbound_message_id = im.id
                       AND l.status = 'CONFIRMED'
                     LIMIT 1) AS step_position
            FROM public.inbound_messages im
            WHERE im.workspace_id = :ws AND im.conversation_id = :cid
              AND im.association_status = 'MATCHED'
            ORDER BY im.received_at ASC, im.id ASC
            """
        )
        # Outbound messages
        outbound_sql = text(
            f"""
            SELECT id, mailbox_id, campaign_id, enrollment_id, sequence_id, step_id,
                   rfc_message_id, content_subject, content_body_html, frozen_destination,
                   frozen_sender_address, frozen_sender_name, status, accepted_at, created_at,
                   cc_addresses,
                   (SELECT {EMAIL_STEP_NUMBER} FROM public.sequence_steps st
                     WHERE st.workspace_id = messages.workspace_id
                       AND st.id = messages.step_id) AS step_position
            FROM public.messages
            WHERE workspace_id = :ws
              AND (
                  conversation_id = :cid
                  OR id IN (
                      SELECT outbound_message_id FROM public.inbound_outreach_links
                      WHERE workspace_id = :ws AND inbound_message_id IN (
                          SELECT id FROM public.inbound_messages
                          WHERE workspace_id = :ws AND conversation_id = :cid
                            AND association_status = 'MATCHED'
                      )
                  )
              )
            ORDER BY created_at ASC, id ASC
            """
        )
        lead_sql = text(
            """
            SELECT e.lead_id
            FROM public.inbound_outreach_links l
            JOIN public.inbound_messages lim
              ON lim.workspace_id = l.workspace_id AND lim.id = l.inbound_message_id
            JOIN public.campaign_enrollments e
              ON e.workspace_id = l.workspace_id AND e.id = l.enrollment_id
            WHERE l.workspace_id = :ws AND lim.conversation_id = :cid
              AND l.status = 'CONFIRMED' AND e.lead_id IS NOT NULL
            ORDER BY l.matched_at DESC
            LIMIT 1
            """
        )

        row, inbound_rows, outbound_rows, lead_row, link_tags = read_together(
            self.session,
            lambda: self.session.execute(conv_sql, ids).mappings().first(),
            lambda: self.session.execute(inbound_sql, ids).mappings().all(),
            lambda: self.session.execute(outbound_sql, ids).mappings().all(),
            lambda: self.session.execute(lead_sql, ids).first(),
            lambda: self._link_tags(workspace_id, [conversation_id]),
            scope=scope_statement("app_api", workspace_id),
        )
        if not row:
            return None

        latest_act = row["latest_activity_at"]
        if isinstance(latest_act, str):
            latest_act = datetime.fromisoformat(latest_act)
        if latest_act.tzinfo is None:
            latest_act = latest_act.replace(tzinfo=UTC)

        created_at = row["created_at"]
        if created_at is not None:
            if isinstance(created_at, str):
                created_at = datetime.fromisoformat(created_at)
            if created_at.tzinfo is None:
                created_at = created_at.replace(tzinfo=UTC)
        else:
            created_at = latest_act

        read_at = row["read_at"]
        if read_at is not None:
            if isinstance(read_at, str):
                read_at = datetime.fromisoformat(read_at)
            if read_at.tzinfo is None:
                read_at = read_at.replace(tzinfo=UTC)

        archived_at = row["archived_at"]
        if archived_at is not None:
            if isinstance(archived_at, str):
                archived_at = datetime.fromisoformat(archived_at)
            if archived_at.tzinfo is None:
                archived_at = archived_at.replace(tzinfo=UTC)

        is_read = bool(read_at is not None and read_at >= latest_act)

        messages: list[MessageThreadItem] = []
        participant_email = ""
        participant_name: str | None = None
        reply_status = "NONE"

        # Build Inbound thread items
        for im in inbound_rows:
            parts = _safe_parse_json(im["participants"])
            from_info = parts.get("from", {})
            sender_name = None
            sender_email = _address(from_info)
            if isinstance(from_info, dict):
                sender_name = from_info.get("name")

            if not participant_email:
                participant_email = sender_email
                participant_name = sender_name

            to_list = parts.get("to", [])
            recipient_email = ""
            recipient_name = None
            if isinstance(to_list, list) and to_list:
                first_to = to_list[0]
                recipient_email = _address(first_to)
                if isinstance(first_to, dict):
                    recipient_name = first_to.get("name")

            ts = im["received_at"]
            if isinstance(ts, str):
                ts = datetime.fromisoformat(ts)
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=UTC)

            reply_status = str(im["association_status"] or "UNRESOLVED")

            messages.append(
                MessageThreadItem(
                    id=UUID(str(im["id"])),
                    direction=MessageDirection.INBOUND,
                    sender_email=sender_email,
                    sender_name=sender_name,
                    recipient_email=recipient_email,
                    recipient_name=recipient_name,
                    cc_emails=[
                        a for a in (_address(c) for c in parts.get("cc") or []) if a
                    ],
                    subject=str(im["subject"] or ""),
                    content_text=im["content_text"],
                    content_html=None,
                    timestamp=ts,
                    sequence_step_position=im["step_position"],
                    association_status=im["association_status"],
                    classification=im["classification"],
                )
            )

        # Build Outbound thread items
        for om in outbound_rows:
            ts = om["accepted_at"] or om["created_at"]
            if isinstance(ts, str):
                ts = datetime.fromisoformat(ts)
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=UTC)

            if not participant_email and om["frozen_destination"]:
                participant_email = om["frozen_destination"]
                participant_name = om["frozen_sender_name"]

            # Sanitize HTML preview for safe rendering
            clean_html = sanitize_html_preview(om["content_body_html"] or "") if om["content_body_html"] else None

            messages.append(
                MessageThreadItem(
                    id=UUID(str(om["id"])),
                    direction=MessageDirection.OUTBOUND,
                    sender_email=str(om["frozen_sender_address"] or ""),
                    sender_name=om["frozen_sender_name"],
                    recipient_email=str(om["frozen_destination"] or ""),
                    recipient_name=None,
                    cc_emails=_cc_list(om["cc_addresses"]),
                    subject=str(om["content_subject"] or ""),
                    content_text=None,
                    content_html=clean_html,
                    timestamp=ts,
                    status=om["status"],
                    sequence_step_id=UUID(str(om["step_id"])) if om["step_id"] else None,
                    sequence_step_position=om["step_position"],
                )
            )

        # Sort messages chronologically
        messages.sort(key=lambda m: (m.timestamp, str(m.id)))

        # Fallback subject if no messages
        subject = "No Subject"
        if messages:
            subject = messages[-1].subject or "No Subject"

        return ConversationDetail(
            id=UUID(str(row["id"])),
            workspace_id=UUID(str(row["workspace_id"])),
            mailbox_id=UUID(str(row["mailbox_id"])),
            mailbox_address=str(row["mailbox_address"] or ""),
            mailbox_provider=str(row["mailbox_provider"] or ""),
            campaign_id=UUID(str(row["campaign_summary_id"])) if row["campaign_summary_id"] else None,
            campaign_name=str(row["campaign_name"]) if row["campaign_name"] else None,
            subject=subject,
            latest_activity_at=latest_act,
            created_at=created_at,
            is_read=is_read,
            read_at=read_at,
            archived_at=archived_at,
            reply_status=reply_status,
            participant_email=participant_email,
            participant_name=participant_name,
            lead_id=UUID(str(lead_row[0])) if lead_row and lead_row[0] else None,
            messages=messages,
            **link_tags[str(conversation_id)],
        )

    # conversations.updated_at/version are maintained by the
    # conversations_touch_row trigger; app_api is only granted read_at and
    # archived_at (migrations 0004/0016), so these UPDATEs must not assign them.
    def mark_read(self, workspace_id: UUID, conversation_id: UUID) -> dict[str, Any] | None:
        """Mark conversation as read idempotently."""
        _safe_set_role(self.session, "app_api")
        _safe_set_workspace(self.session, workspace_id)

        now = datetime.now(UTC)
        query = text(
            """
            UPDATE public.conversations
            SET read_at = :now
            WHERE workspace_id = :ws AND id = :cid
            """
        )
        res = self.session.execute(query, {"ws": str(workspace_id), "cid": str(conversation_id), "now": now})
        if res.rowcount == 0:
            return None

        # Return updated state
        sel = text(
            "SELECT id, read_at, archived_at, latest_activity_at, updated_at FROM public.conversations WHERE workspace_id = :ws AND id = :cid"
        )
        row = self.session.execute(sel, {"ws": str(workspace_id), "cid": str(conversation_id)}).mappings().first()
        if not row:
            return None
        return {
            "id": UUID(str(row["id"])),
            "is_read": True,
            "read_at": row["read_at"],
            "archived_at": row["archived_at"],
            "updated_at": row["updated_at"],
        }

    def mark_unread(self, workspace_id: UUID, conversation_id: UUID) -> dict[str, Any] | None:
        """Mark conversation as unread idempotently."""
        _safe_set_role(self.session, "app_api")
        _safe_set_workspace(self.session, workspace_id)

        query = text(
            """
            UPDATE public.conversations
            SET read_at = NULL
            WHERE workspace_id = :ws AND id = :cid
            """
        )
        res = self.session.execute(query, {"ws": str(workspace_id), "cid": str(conversation_id)})
        if res.rowcount == 0:
            return None

        sel = text(
            "SELECT id, read_at, archived_at, latest_activity_at, updated_at FROM public.conversations WHERE workspace_id = :ws AND id = :cid"
        )
        row = self.session.execute(sel, {"ws": str(workspace_id), "cid": str(conversation_id)}).mappings().first()
        if not row:
            return None
        return {
            "id": UUID(str(row["id"])),
            "is_read": False,
            "read_at": None,
            "archived_at": row["archived_at"],
            "updated_at": row["updated_at"],
        }

    def archive(self, workspace_id: UUID, conversation_id: UUID) -> dict[str, Any] | None:
        """Archive conversation idempotently (requires inbox.manage capability)."""
        _safe_set_role(self.session, "app_api")
        _safe_set_workspace(self.session, workspace_id)

        now = datetime.now(UTC)
        query = text(
            """
            UPDATE public.conversations
            SET archived_at = COALESCE(archived_at, :now)
            WHERE workspace_id = :ws AND id = :cid
            """
        )
        res = self.session.execute(query, {"ws": str(workspace_id), "cid": str(conversation_id), "now": now})
        if res.rowcount == 0:
            return None

        sel = text(
            "SELECT id, read_at, archived_at, latest_activity_at, updated_at FROM public.conversations WHERE workspace_id = :ws AND id = :cid"
        )
        row = self.session.execute(sel, {"ws": str(workspace_id), "cid": str(conversation_id)}).mappings().first()
        if not row:
            return None

        latest_act = row["latest_activity_at"]
        read_at = row["read_at"]
        is_read = bool(read_at and read_at >= latest_act)

        return {
            "id": UUID(str(row["id"])),
            "is_read": is_read,
            "read_at": read_at,
            "archived_at": row["archived_at"],
            "updated_at": row["updated_at"],
        }

    def unarchive(self, workspace_id: UUID, conversation_id: UUID) -> dict[str, Any] | None:
        """Unarchive conversation idempotently (requires inbox.manage capability)."""
        _safe_set_role(self.session, "app_api")
        _safe_set_workspace(self.session, workspace_id)

        query = text(
            """
            UPDATE public.conversations
            SET archived_at = NULL
            WHERE workspace_id = :ws AND id = :cid
            """
        )
        res = self.session.execute(query, {"ws": str(workspace_id), "cid": str(conversation_id)})
        if res.rowcount == 0:
            return None

        sel = text(
            "SELECT id, read_at, archived_at, latest_activity_at, updated_at FROM public.conversations WHERE workspace_id = :ws AND id = :cid"
        )
        row = self.session.execute(sel, {"ws": str(workspace_id), "cid": str(conversation_id)}).mappings().first()
        if not row:
            return None

        latest_act = row["latest_activity_at"]
        read_at = row["read_at"]
        is_read = bool(read_at and read_at >= latest_act)

        return {
            "id": UUID(str(row["id"])),
            "is_read": is_read,
            "read_at": read_at,
            "archived_at": None,
            "updated_at": row["updated_at"],
        }

    def get_sync_status(self, workspace_id: UUID) -> list[MailboxSyncStatusItem]:
        """Fetch synchronization health and status for all mailboxes in the workspace."""
        _safe_set_role(self.session, "app_api")
        _safe_set_workspace(self.session, workspace_id)

        query = text(
            """
            SELECT mb.id AS mailbox_id, mb.original_address AS email_address, mb.provider, mb.connection_state AS connection_status,
                   COALESCE(mss.sync_scope, 'INBOX') AS sync_scope,
                   COALESCE(mss.status, 'UNKNOWN') AS sync_status,
                   mss.last_complete_at,
                   COALESCE(mss.failure_count, 0) AS failure_count
            FROM public.mailboxes mb
            LEFT JOIN public.mailbox_sync_states mss
                   ON mss.workspace_id = mb.workspace_id AND mss.mailbox_id = mb.id AND mss.sync_scope = 'INBOX'
            WHERE mb.workspace_id = :ws
            ORDER BY mb.original_address ASC
            """
        )
        rows = self.session.execute(query, {"ws": str(workspace_id)}).mappings().all()

        items: list[MailboxSyncStatusItem] = []
        for r in rows:
            last_complete = r["last_complete_at"]
            if isinstance(last_complete, str):
                last_complete = datetime.fromisoformat(last_complete)
            if last_complete and last_complete.tzinfo is None:
                last_complete = last_complete.replace(tzinfo=UTC)

            # SMTP doesn't have inbound sync capability
            sync_st = str(r["sync_status"])
            if str(r["provider"]).upper() == "SMTP":
                sync_st = "NOT_SUPPORTED"

            items.append(
                MailboxSyncStatusItem(
                    mailbox_id=UUID(str(r["mailbox_id"])),
                    email_address=str(r["email_address"]),
                    provider=str(r["provider"]),
                    connection_status=str(r["connection_status"]),
                    sync_scope=str(r["sync_scope"]),
                    sync_status=sync_st,
                    last_complete_at=last_complete,
                    failure_count=int(r["failure_count"]),
                )
            )
        return items
