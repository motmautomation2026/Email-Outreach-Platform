"""I-65: secrets in query strings never reach the access log.

uvicorn's access log records the full path with the query string, so invite tokens
(/invitations/verify?token=), the Gmail push secret (/webhooks/gmail?token=) and OAuth
codes (/mailboxes/connect/*/callback?code=) were written to the logs."""

# ruff: noqa: E501
from __future__ import annotations

import logging
import threading
import time

import httpx
import pytest
import uvicorn

from app.core.config import Settings
from app.core.logging import SecretQueryParamFilter, configure_logging

TOKEN = "Zk3-q_9vXyTOKENSECRETabcdefghijklmnopqrstuvw"


def access_record(path: str) -> logging.LogRecord:
    """A record exactly as uvicorn's h11/httptools protocols emit it."""
    return logging.LogRecord(
        "uvicorn.access", logging.INFO, __file__, 0,
        '%s - "%s %s HTTP/%s" %d', ("10.0.0.1:5555", "GET", path, "1.1", 200), None,
    )


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        (f"/api/v1/invitations/verify?token={TOKEN}", "/api/v1/invitations/verify?token=[REDACTED]"),
        (f"/api/v1/webhooks/gmail?token={TOKEN}", "/api/v1/webhooks/gmail?token=[REDACTED]"),
        (
            f"/mailboxes/connect/gmail/callback?state=s1&code={TOKEN}&scope=x",
            "/mailboxes/connect/gmail/callback?state=s1&code=[REDACTED]&scope=x",
        ),
        (f"/x?TOKEN={TOKEN}", "/x?TOKEN=[REDACTED]"),
        ("/api/v1/workspaces?limit=20&cursor=abc", "/api/v1/workspaces?limit=20&cursor=abc"),
        ("/api/v1/health", "/api/v1/health"),
    ],
)
def test_filter_redacts_only_secret_params(path, expected):
    record = access_record(path)
    assert SecretQueryParamFilter().filter(record) is True
    message = record.getMessage()
    assert TOKEN not in message
    assert message == f'10.0.0.1:5555 - "GET {expected} HTTP/1.1" 200'


def test_configure_logging_installs_the_filter_once():
    configure_logging(Settings.current())
    configure_logging(Settings.current())
    filters = logging.getLogger("uvicorn.access").filters
    assert sum(isinstance(f, SecretQueryParamFilter) for f in filters) == 1


async def _app(scope, receive, send):
    assert scope["type"] == "http"
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


def test_real_uvicorn_access_log_never_contains_the_token():
    """The real server, with uvicorn's own logging config applied first and the app's
    configure_logging after it (the order in production: uvicorn configures logging,
    then imports app.main)."""
    config = uvicorn.Config(_app, host="127.0.0.1", port=0, access_log=True, lifespan="off")
    configure_logging(Settings.current())

    lines: list[str] = []

    class Collect(logging.Handler):
        def emit(self, record):
            lines.append(self.format(record))

    access = logging.getLogger("uvicorn.access")
    handler = Collect()
    access.addHandler(handler)
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.05)
        assert server.started
        port = server.servers[0].sockets[0].getsockname()[1]
        response = httpx.get(f"http://127.0.0.1:{port}/api/v1/invitations/verify", params={"token": TOKEN})
        assert response.status_code == 200
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        access.removeHandler(handler)

    joined = "\n".join(lines)
    assert "/api/v1/invitations/verify?token=[REDACTED]" in joined
    assert TOKEN not in joined
