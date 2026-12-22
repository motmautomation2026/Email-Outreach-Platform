from __future__ import annotations

from fastapi import APIRouter, Response, status

from app.core.config import Settings
from app.db.connect_failures import recent_connect_failures
from app.db.health import check_database
from app.services.redis_health import check_redis

router = APIRouter()


@router.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/ready")
def ready(response: Response) -> dict[str, object]:
    settings = Settings.current()
    checks = {
        "database": check_database(settings),
        "redis": check_redis(settings),
    }
    ready_status = all(item["ok"] for item in checks.values())
    if not ready_status:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    try:
        connect_failures: dict[str, int] | None = recent_connect_failures(settings)
    except Exception:  # Redis down: already reported by its own check
        connect_failures = None
    return {
        "status": "ready" if ready_status else "not_ready",
        "checks": checks,
        # Informational (I-90): failed DB connects in any process, last 15 min.
        # Not part of readiness: a refusal in a worker does not mean the API is down.
        "database_connect_failures_15m": connect_failures,
    }

