from __future__ import annotations

import base64
import json
from datetime import datetime
from uuid import UUID

from app.core.errors import AppError

DEFAULT_LIMIT = 25
MAX_LIMIT = 100


def normalize_limit(limit: int) -> int:
    if limit < 1:
        raise AppError("validation_error", "Limit must be at least 1", status_code=422)
    return min(limit, MAX_LIMIT)


def encode_cursor(resource_id: UUID | str) -> str:
    payload = json.dumps(
        {"id": str(resource_id)},
        separators=(",", ":"),
    ).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def decode_cursor(cursor: str | None) -> UUID | None:
    if not cursor:
        return None
    try:
        padded = cursor + ("=" * (-len(cursor) % 4))
        data = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
        return UUID(str(data["id"]))
    except Exception as exc:
        raise AppError(
            "validation_error",
            "Cursor is invalid",
            status_code=422,
        ) from exc


def encode_sorted_cursor(sort: str, key: object, resource_id: UUID | str) -> str:
    """A cursor for a sorted listing: the ordering, the last row's sort key
    (None while paging through the NULL tail) and its id."""
    if isinstance(key, datetime):
        key = key.isoformat()
    payload = json.dumps(
        {"id": str(resource_id), "s": sort, "k": key}, separators=(",", ":")
    ).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def decode_sorted_cursor(
    cursor: str | None, sort: str | None
) -> tuple[str | None, UUID | None]:
    """(sort key, id) to continue after. A cursor only continues the ordering
    that issued it (`sort=None` is the legacy id order and its plain cursors);
    any other one is rejected like a malformed cursor."""
    if not cursor:
        return None, None
    try:
        padded = cursor + ("=" * (-len(cursor) % 4))
        data = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
        if data.get("s") != sort:
            raise ValueError("cursor belongs to another ordering")
        key = data.get("k")
        if key is not None and not isinstance(key, str):
            raise ValueError("cursor sort key is not text")
        return key, UUID(str(data["id"]))
    except Exception as exc:
        raise AppError(
            "validation_error",
            "Cursor is invalid",
            status_code=422,
        ) from exc
