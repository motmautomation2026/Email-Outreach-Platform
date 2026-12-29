from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, get_db
from app.core.auth import AuthenticatedPrincipal
from app.core.errors import AppError
from app.modules.notifications.schemas import (
    NotificationPreferencesIn,
    NotificationPreferencesOut,
)
from app.modules.notifications.service import NotificationService
from app.schemas.profile import ProfileOut, ProfileUpdateIn

router = APIRouter()


@router.get("/me", response_model=ProfileOut)
def get_me(
    principal: AuthenticatedPrincipal = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> ProfileOut:
    row = (
        db.execute(
            text("SELECT id, display_name FROM profiles WHERE id = :id"),
            {"id": str(principal.user_id)},
        )
        .mappings()
        .first()
    )
    if row is None:
        raise AppError("not_found", "Profile not found", status_code=404)
    return ProfileOut(
        id=row["id"], display_name=row["display_name"], email=principal.email
    )


@router.patch("/me", response_model=ProfileOut)
def update_me(
    payload: ProfileUpdateIn,
    principal: AuthenticatedPrincipal = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> ProfileOut:
    # WHERE id = caller; the profiles_api_update RLS policy enforces the same.
    row = (
        db.execute(
            text(
                "UPDATE profiles SET display_name = :name WHERE id = :id "
                "RETURNING id, display_name"
            ),
            {"id": str(principal.user_id), "name": payload.display_name},
        )
        .mappings()
        .first()
    )
    if row is None:
        raise AppError("not_found", "Profile not found", status_code=404)
    return ProfileOut(
        id=row["id"], display_name=row["display_name"], email=principal.email
    )


@router.get("/me/preferences", response_model=dict[str, Any])
def get_my_preferences(
    principal: AuthenticatedPrincipal = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    row = (
        db.execute(
            text("SELECT preferences FROM profiles WHERE id = :id"),
            {"id": str(principal.user_id)},
        )
        .mappings()
        .first()
    )
    if row is None:
        raise AppError("not_found", "Profile not found", status_code=404)
    return dict(row["preferences"] or {})


@router.patch("/me/preferences", response_model=dict[str, Any])
def update_my_preferences(
    payload: dict[str, Any],
    principal: AuthenticatedPrincipal = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    current_raw = (
        db.execute(
            text("SELECT preferences FROM profiles WHERE id = :id"),
            {"id": str(principal.user_id)},
        )
        .mappings()
        .first()
    )
    prefs = (current_raw["preferences"] if current_raw else None) or {}
    current = dict(prefs)
    current.update(payload)

    db.execute(
        text(
            """
            UPDATE profiles
            SET preferences = CAST(:prefs AS jsonb),
                updated_at = statement_timestamp()
            WHERE id = :id
            """
        ),
        {"id": str(principal.user_id), "prefs": json.dumps(current)},
    )
    return current


@router.get(
    "/me/notifications/preferences", response_model=NotificationPreferencesOut
)
def get_my_notification_preferences(
    principal: AuthenticatedPrincipal = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> NotificationPreferencesOut:
    return NotificationService(db).get_user_preferences(principal.user_id)


@router.patch(
    "/me/notifications/preferences", response_model=NotificationPreferencesOut
)
def update_my_notification_preferences(
    payload: NotificationPreferencesIn,
    principal: AuthenticatedPrincipal = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> NotificationPreferencesOut:
    return NotificationService(db).update_user_preferences(principal.user_id, payload)
