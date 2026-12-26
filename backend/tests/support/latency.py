"""Latency harness (I-108): the real API against a throwaway Postgres that is
`--delay-ms` away, to see what production (Paris to Mumbai) feels like.

    cd backend && python -m tests.support.latency            # API on :4020, 130 ms
    cd frontend && node e2e/latency/measure.mjs              # opens the main pages

A TCP proxy delays every byte by half the round trip in each direction and counts
the real round trips, so psycopg's BEGIN, COMMIT, pings and connection set-up are
all included. Authentication is stubbed (one seeded OWNER) and so are the two
Supabase auth routes the frontend calls. Local only; no email, no Supabase.
"""

# ruff: noqa: E501
from __future__ import annotations

import argparse
import os
import queue
import socket
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from tests.support.real_pg import MIGRATOR, as_user, throwaway_database
from tests.support.real_seed import World, _insert, seed_world


class DelayProxy:
    """Forwards 127.0.0.1:port to the database, half `delay_ms` late each way."""

    def __init__(self, target: tuple[str, int], delay_ms: float) -> None:
        self.target = target
        self.one_way = delay_ms / 2000
        self.round_trips = 0
        self.connections = 0
        self._lock = threading.Lock()
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                client, _ = self._listener.accept()
            except OSError:
                return
            server = socket.create_connection(self.target)
            for sock in (client, server):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            with self._lock:
                self.connections += 1
            # True while the client's turn to speak would start a new round trip.
            turn = [True]
            self._pump(client, server, lambda t=turn: self._sent(t))
            self._pump(server, client, lambda t=turn: t.__setitem__(0, True))

    def _sent(self, turn: list[bool]) -> None:
        if turn[0]:
            turn[0] = False
            with self._lock:
                self.round_trips += 1

    def _pump(self, src: socket.socket, dst: socket.socket, on_data: Any) -> None:
        line: queue.Queue[tuple[float, bytes]] = queue.Queue()

        def read() -> None:
            while True:
                try:
                    data = src.recv(65536)
                except OSError:
                    data = b""
                if data:
                    on_data()
                line.put((time.perf_counter() + self.one_way, data))
                if not data:
                    return

        def write() -> None:
            while True:
                due, data = line.get()
                if (wait := due - time.perf_counter()) > 0:
                    time.sleep(wait)
                try:
                    if not data:
                        dst.shutdown(socket.SHUT_WR)
                        return
                    dst.sendall(data)
                except OSError:
                    return

        threading.Thread(target=read, daemon=True).start()
        threading.Thread(target=write, daemon=True).start()

    def close(self) -> None:
        self._listener.close()


def seed_pages(conn: Any) -> World:
    """seed_world plus enough of everything for the main pages to have rows."""
    now = datetime.now(UTC)
    w = seed_world(conn, campaign_type="STANDARD", members=60)
    conn.execute("SET session_replication_role = replica")
    conn.execute("UPDATE public.profiles SET display_name = 'Olga Owner' WHERE id = %s", [w.owner])
    mailboxes = [w.mailbox_id] + [uuid.uuid4() for _ in range(3)]
    for i, mailbox in enumerate(mailboxes):
        if i:
            _insert(conn, "mailboxes", id=mailbox, workspace_id=w.ws, provider="SMTP", original_address=f"sender{i}@acme.test")
        _insert(conn, "mailbox_connections", workspace_id=w.ws, mailbox_id=mailbox, generation=1, auth_mechanism="SMTP_PASSWORD",
                credential_ciphertext=b"x", nonce=b"0" * 12, encryption_key_id="v1")
        _insert(conn, "campaign_mailboxes", workspace_id=w.ws, campaign_id=w.campaign_id, mailbox_id=mailbox, allocation_position=i)
    lists = [uuid.uuid4() for _ in range(3)]
    for i, list_id in enumerate(lists):
        _insert(conn, "lead_lists", id=list_id, workspace_id=w.ws, name=f"List {i}")
    _insert(conn, "audience_capture_sources", workspace_id=w.ws, campaign_id=w.campaign_id, audience_id=w.audience_id,
            list_id=lists[0], captured_list_revision=1, gate_held=False, released_at=now)
    for i, lead in enumerate(w.lead_ids):
        _insert(conn, "lead_list_memberships", workspace_id=w.ws, list_id=lists[i % 3], lead_id=lead)
    for i in range(1, 40):
        enrollment, message = uuid.uuid4(), uuid.uuid4()
        sent_at = now - timedelta(days=i % 14, hours=2)
        mailbox = mailboxes[i % 4]
        _insert(conn, "campaign_enrollments", id=enrollment, workspace_id=w.ws, campaign_id=w.campaign_id, audience_id=w.audience_id,
                audience_member_id=w.member_ids[i], sequence_id=w.sequence_id, lead_id=w.lead_ids[i], address_id=w.address_ids[i],
                frozen_destination=f"lead{i}@target{i}.test", state="ACTIVE", next_step_id=w.step2, next_sequence_position=3,
                assigned_mailbox_id=mailbox, frozen_variables={"first_name": f"Lead{i}"})
        conversation = uuid.uuid4()
        _insert(conn, "messages", id=message, workspace_id=w.ws, purpose="CAMPAIGN", campaign_id=w.campaign_id, enrollment_id=enrollment,
                sequence_id=w.sequence_id, step_id=w.step1, mailbox_id=mailbox, address_id=w.address_ids[i], status="SENT",
                accepted_at=sent_at, due_at=sent_at, anchor_at=sent_at, rendered_at=sent_at, content_subject="Quick idea", content_body_html="<p>Hi</p>",
                content_digest="a" * 64, frozen_destination=f"lead{i}@target{i}.test", frozen_sender_address="sender@acme.test",
                rfc_message_id=f"<out-{i}@acme.test>")
        if i % 2:
            _insert(conn, "message_events", workspace_id=w.ws, message_id=message, kind="OPENED", source="PIXEL",
                    first_occurred_at=sent_at, last_occurred_at=sent_at, qualified_at=sent_at, qualified_count=1)
        if i > 30:
            if i % 2:
                _insert(conn, "message_events", workspace_id=w.ws, message_id=message, kind="BOUNCED", bounce_type="HARD",
                        source="DSN", first_occurred_at=sent_at, last_occurred_at=sent_at)
            continue
        # Thirty conversations: the inbox shows a full first page.
        inbound = uuid.uuid4()
        _insert(conn, "conversations", id=conversation, workspace_id=w.ws, mailbox_id=mailbox, provider_thread_id=f"t{i}", latest_activity_at=sent_at)
        _insert(conn, "inbound_messages", id=inbound, workspace_id=w.ws, mailbox_id=mailbox, conversation_id=conversation,
                connection_generation=1, provider_message_id=f"in-{i}", subject="Re: Quick idea", content_text="Sounds good",
                participants={"from": {"address": f"lead{i}@target{i}.test", "name": f"Lead{i}"}}, received_at=sent_at,
                association_status="MATCHED", classification="OUT_OF_OFFICE" if i % 4 == 0 else "HUMAN_REPLY",
                in_reply_to=f"<out-{i}@acme.test>")
        _insert(conn, "inbound_outreach_links", workspace_id=w.ws, mailbox_id=mailbox, inbound_message_id=inbound, outbound_message_id=message,
                campaign_id=w.campaign_id, enrollment_id=enrollment, evidence_type="IN_REPLY_TO", confidence="HIGH", status="CONFIRMED", matched_at=sent_at)
        _insert(conn, "recipient_outcomes", workspace_id=w.ws, enrollment_id=enrollment, kind="REPLIED", source_key=f"k{i}", occurred_at=sent_at)
    _insert(conn, "safety_holds", workspace_id=w.ws, source_work_identity="seed", target_kind="MAILBOX",
            target_mailbox_id=mailboxes[1], status="ACTIVE", reason="Bounce rate")
    for i in range(12):
        _insert(conn, "campaigns", id=uuid.uuid4(), workspace_id=w.ws, name=f"Draft {i}", creator_id=w.owner)
    conn.execute("SET session_replication_role = origin")
    conn.execute("ANALYZE")
    return w


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=4020)
    parser.add_argument("--delay-ms", type=float, default=130)
    parser.add_argument("--frontend", default="http://127.0.0.1:3120")
    args = parser.parse_args()

    import fakeredis
    import psycopg
    import uvicorn

    with throwaway_database(supabase_like=True) as uri:
        with psycopg.connect(uri, autocommit=True) as conn:
            world = seed_pages(conn)
        parts = urlsplit(as_user(uri, MIGRATOR))
        proxy = DelayProxy(("127.0.0.1", parts.port or 5432), args.delay_ms)
        redis = fakeredis.TcpFakeServer(("127.0.0.1", 0))
        threading.Thread(target=redis.serve_forever, daemon=True).start()
        # Environment beats the repo-root .env, so nothing real is reachable.
        os.environ.update(
            APP_ENV="test",
            DATABASE_URL=parts._replace(netloc=f"{MIGRATOR}@127.0.0.1:{proxy.port}").geturl(),
            REDIS_URL=f"redis://127.0.0.1:{redis.server_address[1]}/0",
            SUPABASE_URL="http://127.0.0.1:1",
            SUPABASE_JWT_SECRET="harness",
            BACKEND_CORS_ORIGINS=args.frontend,
            LOG_FORMAT="text",
            PERSONALIZATION_ENABLED="false",
        )
        from app.api.deps import get_verified_principal
        from app.core.auth import AuthenticatedPrincipal
        from app.main import create_app

        app = create_app()
        app.dependency_overrides[get_verified_principal] = lambda: AuthenticatedPrincipal(
            user_id=world.owner, email="owner@acme.test"
        )

        @app.get("/__harness")
        def harness() -> dict[str, Any]:
            conversation = None
            with psycopg.connect(uri) as conn:
                conversation = conn.execute("SELECT id FROM public.conversations LIMIT 1").fetchone()[0]
            return {
                "workspace": world.ws,
                "user": world.owner,
                "campaign": world.campaign_id,
                "mailbox": world.mailbox_id,
                "conversation": conversation,
                "round_trips": proxy.round_trips,
                "connections": proxy.connections,
                "delay_ms": args.delay_ms,
            }

        @app.get("/auth/v1/user")
        def user() -> dict[str, Any]:
            # Supabase Auth sits next to the database: one round trip away too
            # (Next.js calls it from its middleware on every navigation).
            time.sleep(args.delay_ms / 1000)
            return {"id": world.owner, "aud": "authenticated", "role": "authenticated", "email": "owner@acme.test",
                    "app_metadata": {}, "user_metadata": {}, "created_at": "2026-01-01T00:00:00Z"}

        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=args.port, log_level="warning"))

        @app.get("/__stop")
        def stop() -> None:
            server.should_exit = True  # a killed process would leave Postgres running

        server.run()


if __name__ == "__main__":
    main()
