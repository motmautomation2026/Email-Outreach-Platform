from __future__ import annotations

from app.core.config import Settings
from app.db.session import engine_from_settings


def check_database(settings: Settings) -> dict[str, object]:
    try:
        # One message, so one round trip (I-108): PostgreSQL runs it as a single
        # transaction of its own, which also keeps the timeout local to it.
        with (
            engine_from_settings(settings)
            .connect()
            .execution_options(isolation_level="AUTOCOMMIT") as connection
        ):
            connection.exec_driver_sql(
                "select set_config('statement_timeout', "
                f"'{settings.db_statement_timeout_ms:d}', true); select 1"
            )
        return {"ok": True}
    except Exception as exc:
        return {"ok": False, "error": exc.__class__.__name__}
