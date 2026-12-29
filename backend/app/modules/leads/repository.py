from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any, cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.modules.leads.fields import PROFILE_FIELD_NAMES, SEARCHABLE_PROFILE_COLUMNS


def contains_pattern(value: str) -> str:
    """A LIKE pattern matching `value` literally, anywhere in the column.

    "%" and "_" in what the user typed are ordinary characters, not wildcards;
    queries using this must say ESCAPE '\\'.
    """
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


# Lead list orderings: sort name -> (key expression, direction). None is the
# original id order. Keys are case-insensitive; a blank name or company is NULL
# and sorts last in both directions. The name matches the list's display of
# "first last". Built from immutable functions only (not concat_ws) so an
# expression index can match it.
_NAME_KEY = (
    "NULLIF(lower(btrim(COALESCE(l.first_name, '') || ' ' "
    "|| COALESCE(l.last_name, ''))), '')"
)
_COMPANY_KEY = "NULLIF(lower(btrim(l.company)), '')"
_LIST_ORDERS: dict[str | None, tuple[str | None, str]] = {
    None: (None, "ASC"),
    "created_desc": ("l.created_at", "DESC"),
    "created_asc": ("l.created_at", "ASC"),
    "name_asc": (_NAME_KEY, "ASC"),
    "name_desc": (_NAME_KEY, "DESC"),
    "email_asc": ("lower(l.original_address)", "ASC"),
    "email_desc": ("lower(l.original_address)", "DESC"),
    "company_asc": (_COMPANY_KEY, "ASC"),
    "company_desc": (_COMPANY_KEY, "DESC"),
}
_LIST_KEY_PARAMS = {
    sort: "CAST(:after_key AS timestamptz)" if key == "l.created_at" else ":after_key"
    for sort, (key, _) in _LIST_ORDERS.items()
}


class LeadRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def ensure_recipient_address(
        self, *, workspace_id: UUID, canonical_address: str, original_display: str
    ) -> None:
        self.session.execute(
            text(
                """
                INSERT INTO recipient_addresses
                    (workspace_id, canonical_address, normalization_version,
                     original_display)
                VALUES
                    (:workspace_id, :canonical_address, 1, :original_display)
                ON CONFLICT (workspace_id, canonical_address, normalization_version)
                DO NOTHING
                """
            ),
            {
                "workspace_id": str(workspace_id),
                "canonical_address": canonical_address,
                "original_display": original_display,
            },
        )

    def create_lead(
        self,
        *,
        workspace_id: UUID,
        original_address: str,
        canonical_address: str,
        first_name: str | None,
        last_name: str | None,
        company: str | None,
        title: str | None,
        profile: Mapping[str, Any],
        custom_fields: dict[str, Any],
    ) -> Mapping[str, Any]:
        # Column names come from the fixed PROFILE_FIELD_NAMES tuple, never from input.
        profile_columns = ", ".join(PROFILE_FIELD_NAMES)
        profile_params = ", ".join(f":{name}" for name in PROFILE_FIELD_NAMES)
        return cast(
            Mapping[str, Any],
            self.session.execute(
                text(
                    f"""
                    INSERT INTO leads
                        (workspace_id, original_address, canonical_address,
                         normalization_version, first_name, last_name, company,
                         title, {profile_columns}, custom_fields)
                    VALUES
                        (:workspace_id, :original_address, :canonical_address, 1,
                         :first_name, :last_name, :company, :title,
                         {profile_params}, CAST(:custom_fields AS jsonb))
                    RETURNING *
                    """
                ),
                {
                    "workspace_id": str(workspace_id),
                    "original_address": original_address,
                    "canonical_address": canonical_address,
                    "first_name": first_name,
                    "last_name": last_name,
                    "company": company,
                    "title": title,
                    **{name: profile.get(name) for name in PROFILE_FIELD_NAMES},
                    "custom_fields": json.dumps(custom_fields),
                },
            )
            .mappings()
            .one()
        )

    @staticmethod
    def _lead_filters(
        *,
        workspace_id: UUID,
        status: str | None,
        query: str | None,
        list_id: UUID | None,
    ) -> tuple[list[str], dict[str, Any]]:
        """The leads a listing matches; shared by the page and its total."""
        clauses = ["l.workspace_id = :workspace_id"]
        params: dict[str, Any] = {"workspace_id": str(workspace_id)}
        if status is not None:
            clauses.append("l.status = :status")
            params["status"] = status
        if query:
            searchable = [
                "canonical_address",
                "first_name",
                "last_name",
                "company",
                "title",
                *SEARCHABLE_PROFILE_COLUMNS,
            ]
            matches = " OR ".join(
                f"l.{column} ILIKE :query ESCAPE '\\'" for column in searchable
            )
            clauses.append(f"({matches})")
            params["query"] = contains_pattern(query)
        if list_id is not None:
            clauses.append(
                """
                EXISTS (
                    SELECT 1
                    FROM lead_list_memberships llm_filter
                    WHERE llm_filter.workspace_id = l.workspace_id
                      AND llm_filter.lead_id = l.id
                      AND llm_filter.list_id = :list_id
                )
                """
            )
            params["list_id"] = str(list_id)
        return clauses, params

    def count_leads(
        self,
        *,
        workspace_id: UUID,
        status: str | None,
        query: str | None,
        list_id: UUID | None,
    ) -> int:
        clauses, params = self._lead_filters(
            workspace_id=workspace_id, status=status, query=query, list_id=list_id
        )
        return int(
            self.session.execute(
                text(f"SELECT count(*) FROM leads l WHERE {' AND '.join(clauses)}"),
                params,
            ).scalar_one()
        )

    def list_leads(
        self,
        *,
        workspace_id: UUID,
        limit: int,
        after_id: UUID | None,
        status: str | None,
        query: str | None,
        list_id: UUID | None,
        sort: str | None = None,
        after_key: str | None = None,
        offset: int = 0,
    ) -> Sequence[Mapping[str, Any]]:
        clauses, params = self._lead_filters(
            workspace_id=workspace_id, status=status, query=query, list_id=list_id
        )
        params |= {"limit": limit, "offset": offset}
        # `sort` is one of _LIST_ORDERS' keys (validated by the caller); its SQL
        # fragments are constants, never request text.
        key_sql, direction = _LIST_ORDERS[sort]
        if key_sql is None:
            order_sql = "l.id ASC"
            if after_id is not None:
                clauses.append("l.id > :after_id")
                params["after_id"] = str(after_id)
        else:
            comparison = ">" if direction == "ASC" else "<"
            order_sql = f"{key_sql} {direction} NULLS LAST, l.id {direction}"
            if after_id is not None and after_key is None:
                # Already inside the NULL tail, which comes last either way.
                clauses.append(f"{key_sql} IS NULL AND l.id {comparison} :after_id")
            elif after_id is not None:
                # Keyset on (sort key, id); the NULL tail still follows.
                key_param = _LIST_KEY_PARAMS[sort]
                clauses.append(
                    f"(({key_sql}, l.id) {comparison} ({key_param}, :after_id)"
                    f" OR {key_sql} IS NULL)"
                )
                params["after_key"] = after_key
            if after_id is not None:
                params["after_id"] = str(after_id)
        where_sql = " AND ".join(clauses)
        return cast(
            Sequence[Mapping[str, Any]],
            self.session.execute(
                text(
                    f"""
                    SELECT l.*,
                           COALESCE(COUNT(llm.list_id), 0)::integer AS list_count,
                           {key_sql or "NULL"} AS sort_key
                    FROM leads l
                    LEFT JOIN lead_list_memberships llm
                      ON llm.workspace_id = l.workspace_id
                     AND llm.lead_id = l.id
                    WHERE {where_sql}
                    GROUP BY l.id
                    ORDER BY {order_sql}
                    LIMIT :limit OFFSET :offset
                    """
                ),
                params,
            )
            .mappings()
            .all()
        )

    def get_lead(
        self, *, workspace_id: UUID, lead_id: UUID
    ) -> Mapping[str, Any] | None:
        return cast(
            Mapping[str, Any] | None,
            self.session.execute(
                text(
                    """
                    SELECT *
                    FROM leads
                    WHERE workspace_id = :workspace_id
                      AND id = :id
                    """
                ),
                {"workspace_id": str(workspace_id), "id": str(lead_id)},
            )
            .mappings()
            .first()
        )

    def get_lead_lists(
        self, *, workspace_id: UUID, lead_id: UUID
    ) -> Sequence[Mapping[str, Any]]:
        return cast(
            Sequence[Mapping[str, Any]],
            self.session.execute(
                text(
                    """
                    SELECT ll.id, ll.name, ll.archived_at
                    FROM lead_lists ll
                    JOIN lead_list_memberships llm
                      ON llm.workspace_id = ll.workspace_id
                     AND llm.list_id = ll.id
                    WHERE ll.workspace_id = :workspace_id
                      AND llm.lead_id = :lead_id
                    ORDER BY ll.id ASC
                    """
                ),
                {"workspace_id": str(workspace_id), "lead_id": str(lead_id)},
            )
            .mappings()
            .all()
        )

    def update_lead(
        self,
        *,
        workspace_id: UUID,
        lead_id: UUID,
        expected_version: int,
        values: Mapping[str, Any],
    ) -> Mapping[str, Any] | None:
        assignments: list[str] = []
        params: dict[str, Any] = {
            "workspace_id": str(workspace_id),
            "id": str(lead_id),
            "expected_version": expected_version,
        }
        for key, value in values.items():
            if key == "custom_fields":
                assignments.append("custom_fields = CAST(:custom_fields AS jsonb)")
                params[key] = json.dumps(value)
            elif key == "archived_at" and value == "now":
                assignments.append("archived_at = pg_catalog.transaction_timestamp()")
            else:
                assignments.append(f"{key} = :{key}")
                params[key] = value

        return cast(
            Mapping[str, Any] | None,
            self.session.execute(
                text(
                    f"""
                    UPDATE leads
                    SET {', '.join(assignments)}
                    WHERE workspace_id = :workspace_id
                      AND id = :id
                      AND version = :expected_version
                    RETURNING *
                    """
                ),
                params,
            )
            .mappings()
            .first()
        )

    def create_list(self, *, workspace_id: UUID, name: str) -> Mapping[str, Any]:
        return cast(
            Mapping[str, Any],
            self.session.execute(
                text(
                    """
                    INSERT INTO lead_lists (workspace_id, name)
                    VALUES (:workspace_id, :name)
                    RETURNING *
                    """
                ),
                {"workspace_id": str(workspace_id), "name": name},
            )
            .mappings()
            .one()
        )

    def list_lists(
        self,
        *,
        workspace_id: UUID,
        limit: int,
        after_id: UUID | None,
        status: str = "ACTIVE",
    ) -> Sequence[Mapping[str, Any]]:
        clauses = ["ll.workspace_id = :workspace_id"]
        if status == "ACTIVE":
            clauses.append("ll.archived_at IS NULL")
        elif status == "ARCHIVED":
            clauses.append("ll.archived_at IS NOT NULL")
        params: dict[str, Any] = {"workspace_id": str(workspace_id), "limit": limit}
        if after_id is not None:
            clauses.append("ll.id > :after_id")
            params["after_id"] = str(after_id)

        return cast(
            Sequence[Mapping[str, Any]],
            self.session.execute(
                text(
                    f"""
                    SELECT ll.*,
                           COALESCE(COUNT(llm.lead_id), 0)::integer AS member_count
                    FROM lead_lists ll
                    LEFT JOIN lead_list_memberships llm
                      ON llm.workspace_id = ll.workspace_id
                     AND llm.list_id = ll.id
                    WHERE {' AND '.join(clauses)}
                    GROUP BY ll.id
                    ORDER BY ll.id ASC
                    LIMIT :limit
                    """
                ),
                params,
            )
            .mappings()
            .all()
        )

    def get_list(
        self, *, workspace_id: UUID, list_id: UUID
    ) -> Mapping[str, Any] | None:
        return cast(
            Mapping[str, Any] | None,
            self.session.execute(
                text(
                    """
                    SELECT ll.*,
                           COALESCE(COUNT(llm.lead_id), 0)::integer AS member_count
                    FROM lead_lists ll
                    LEFT JOIN lead_list_memberships llm
                      ON llm.workspace_id = ll.workspace_id
                     AND llm.list_id = ll.id
                    WHERE ll.workspace_id = :workspace_id
                      AND ll.id = :id
                    GROUP BY ll.id
                    """
                ),
                {"workspace_id": str(workspace_id), "id": str(list_id)},
            )
            .mappings()
            .first()
        )

    def update_list(
        self,
        *,
        workspace_id: UUID,
        list_id: UUID,
        expected_version: int,
        name: str | None = None,
        archive: bool = False,
        unarchive: bool = False,
    ) -> Mapping[str, Any] | None:
        assignments: list[str] = []
        params: dict[str, Any] = {
            "workspace_id": str(workspace_id),
            "id": str(list_id),
            "expected_version": expected_version,
        }
        if name is not None:
            assignments.append("name = :name")
            params["name"] = name
        if archive:
            assignments.append("archived_at = pg_catalog.transaction_timestamp()")
        if unarchive:
            assignments.append("archived_at = NULL")
        return cast(
            Mapping[str, Any] | None,
            self.session.execute(
                text(
                    f"""
                    UPDATE lead_lists
                    SET {', '.join(assignments)}
                    WHERE workspace_id = :workspace_id
                      AND id = :id
                      AND version = :expected_version
                    RETURNING *,
                        (
                            SELECT COUNT(*)::integer
                            FROM lead_list_memberships llm
                            WHERE llm.workspace_id = lead_lists.workspace_id
                              AND llm.list_id = lead_lists.id
                        ) AS member_count
                    """
                ),
                params,
            )
            .mappings()
            .first()
        )

    def add_member(
        self, *, workspace_id: UUID, list_id: UUID, lead_id: UUID, actor_id: UUID
    ) -> None:
        self.session.execute(
            text(
                """
                INSERT INTO lead_list_memberships
                    (workspace_id, list_id, lead_id, added_by)
                VALUES
                    (:workspace_id, :list_id, :lead_id, :added_by)
                ON CONFLICT (workspace_id, list_id, lead_id) DO NOTHING
                """
            ),
            {
                "workspace_id": str(workspace_id),
                "list_id": str(list_id),
                "lead_id": str(lead_id),
                "added_by": str(actor_id),
            },
        )

    def remove_member(
        self, *, workspace_id: UUID, list_id: UUID, lead_id: UUID
    ) -> None:
        self.session.execute(
            text(
                """
                DELETE FROM lead_list_memberships
                WHERE workspace_id = :workspace_id
                  AND list_id = :list_id
                  AND lead_id = :lead_id
                """
            ),
            {
                "workspace_id": str(workspace_id),
                "list_id": str(list_id),
                "lead_id": str(lead_id),
            },
        )

    def list_members(
        self,
        *,
        workspace_id: UUID,
        list_id: UUID,
        limit: int,
        after_id: UUID | None,
    ) -> Sequence[Mapping[str, Any]]:
        clauses = ["llm.workspace_id = :workspace_id", "llm.list_id = :list_id"]
        params: dict[str, Any] = {
            "workspace_id": str(workspace_id),
            "list_id": str(list_id),
            "limit": limit,
        }
        if after_id is not None:
            clauses.append("llm.lead_id > :after_id")
            params["after_id"] = str(after_id)
        return cast(
            Sequence[Mapping[str, Any]],
            self.session.execute(
                text(
                    f"""
                    SELECT l.*, llm.added_by, llm.added_at
                    FROM lead_list_memberships llm
                    JOIN leads l
                      ON l.workspace_id = llm.workspace_id
                     AND l.id = llm.lead_id
                    WHERE {' AND '.join(clauses)}
                    ORDER BY llm.lead_id ASC
                    LIMIT :limit
                    """
                ),
                params,
            )
            .mappings()
            .all()
        )
