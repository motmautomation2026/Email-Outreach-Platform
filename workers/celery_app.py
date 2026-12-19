from __future__ import annotations

import ssl
from urllib.parse import urlparse

from app.core.config import Settings
from app.core.logging import configure_logging
from celery import Celery


def create_celery_app(settings: Settings | None = None) -> Celery:
    settings = settings or Settings.current()
    configure_logging(settings, service_name="worker")
    celery = Celery("email_outreach", broker=settings.redis_url, backend=settings.redis_url)
    conf: dict[str, object] = {
        "task_serializer": "json",
        "accept_content": ["json"],
        "result_serializer": "json",
        "timezone": "UTC",
        "enable_utc": True,
        "task_default_queue": "maintenance",
        "task_routes": {
            "infrastructure.smoke": {"queue": "maintenance"},
            "email.send": {"queue": "email.send"},
            "event.process": {"queue": "webhooks"},
            "mailbox.sync": {"queue": "mailbox.sync"},
        },
        "worker_prefetch_multiplier": 1,
        "task_acks_late": False,
        "broker_connection_retry_on_startup": True,
    }
    if urlparse(settings.redis_url).scheme == "rediss":
        # kombu's redis transport does not verify TLS certs unless told to;
        # require verification explicitly rather than relying on its default.
        ssl_options = {"ssl_cert_reqs": ssl.CERT_REQUIRED}
        conf["broker_use_ssl"] = ssl_options
        conf["redis_backend_use_ssl"] = ssl_options
    celery.conf.update(**conf)
    return celery


celery_app = create_celery_app()

import workers.tasks  # noqa: F401
import workers.imports  # noqa: F401
import workers.campaigns  # noqa: F401
import workers.send_task  # noqa: F401
import workers.events  # noqa: F401
import workers.sync_task  # noqa: F401
import workers.personalization  # noqa: F401
import workers.sheets_sync  # noqa: F401

