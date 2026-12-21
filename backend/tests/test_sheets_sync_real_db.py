"""Google Sheets sync (ADR-0024, migration 0053) against a REAL PostgreSQL.

Built on the supabase_like mimic (migrations 0001-0053 applied by a NOSUPERUSER
login that SETs the runtime roles, as production does). The API service runs as
app_api, the runner as app_worker_general and discovery as app_scheduler, with RLS
and column grants enforced. Google is an in-memory FakeSheets; nothing touches the
production-linked Supabase project.
"""

# ruff: noqa: E402, E501
from __future__ import annotations

import base64
import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest

pytest.importorskip("pgserver")
psycopg = pytest.importorskip("psycopg")

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import SecretStr
from sqlalchemy import create_engine, text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import sessionmaker

from app.api.deps import WorkspaceContext
from app.core.config import Settings
from app.core.errors import AppError
from app.db.context import set_transaction_context
from app.modules.sheets_sync.google_client import SheetsError
from app.modules.sheets_sync.repository import SheetSyncRepository
from app.modules.sheets_sync.schemas import SheetSyncSaveIn
from app.modules.sheets_sync.service import SheetSyncRunner, SheetSyncService
from tests.support.fake_sheets import FakeSheets
from tests.support.pause_support import FakeProducer, force_status
from tests.support.real_pg import MIGRATOR, as_user, throwaway_database
from tests.support.real_seed import World, _insert, seed_world

pytestmark = pytest.mark.filterwarnings("ignore")

SHEET = "1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"
HEADERS = [
    "STATUS",
    "EMAIL",
    "FULL NAME",
    "SUBJECT LINE",
    "OPENED",
    "REPLIED",
    "REPLY SUMMARY",
    "EMAIL SENT DATE",
    "COMMENTS",
]
MAPPING = {
    "STATUS": "status",
    "EMAIL": "email",
    "FULL NAME": "full_name",
    "SUBJECT LINE": "subject",
    "OPENED": "opened",
    "REPLIED": "replied",
    "REPLY SUMMARY": "reply_excerpt",
    "EMAIL SENT DATE": "first_sent_at",
    "COMMENTS": "team",
}


@pytest.fixture(scope="module")
def uri():
    with throwaway_database(supabase_like=True) as value:
        yield value


@pytest.fixture(scope="module")
def session_factory(uri):
    login = as_user(uri, MIGRATOR)
    engine = create_engine(
        "postgresql+psycopg://" + login.split("://", 1)[1], future=True
    )
    yield sessionmaker(
        bind=engine, autoflush=False, expire_on_commit=False, future=True
    )
    engine.dispose()


@pytest.fixture()
def su(uri):
    conn = psycopg.connect(uri, autocommit=True)
    yield conn
    conn.close()


@pytest.fixture(scope="module")
def settings() -> Settings:
    pem = (
        rsa.generate_private_key(public_exponent=65537, key_size=2048)
        .private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        .decode()
    )
    info = {
        "type": "service_account",
        "private_key": pem,
        "private_key_id": "k",
        "client_email": "robot@p.iam.gserviceaccount.com",
        "client_id": "1",
        "token_uri": "https://oauth2.googleapis.com/token",
    }
    s = Settings.current().model_copy()
    s.google_sheets_service_account_json = SecretStr(
        base64.b64encode(json.dumps(info).encode()).decode()
    )
    return s


def sent_world(su) -> World:
    """A RUNNING campaign whose first email to lead0 was SENT, opened (qualified) and
    replied to; lead1 was never emailed."""
    w = seed_world(su, running=True, campaign_type="STANDARD", members=2, config={})
    now = datetime(2026, 12, 19, 10, 0, tzinfo=UTC)
    su.execute("SET session_replication_role = replica")
    su.execute(
        """UPDATE public.messages SET status='SENT', accepted_at=%s, due_at=%s, anchor_at=%s,
                  rendered_at=%s, content_subject='Quick idea for Target0',
                  content_body_html='<p>Hi</p>', content_digest=%s,
                  frozen_destination='lead0@target0.test', frozen_sender_address='sender@acme.test',
                  rfc_message_id='<m1@acme.test>' WHERE id=%s""",
        [now, now, now, now, "a" * 64, w.message1_id],
    )
    su.execute(
        """INSERT INTO public.message_events (workspace_id, message_id, kind, source,
               first_occurred_at, last_occurred_at, qualified_at, qualified_count)
           VALUES (%s, %s, 'OPENED', 'pixel', %s, %s, %s, 1)""",
        [w.ws, w.message1_id, now, now, now + timedelta(hours=1)],
    )
    conv, inbound = uuid.uuid4(), uuid.uuid4()
    _insert(su, "conversations", id=conv, workspace_id=w.ws, mailbox_id=w.mailbox_id)
    _insert(
        su,
        "inbound_messages",
        id=inbound,
        workspace_id=w.ws,
        mailbox_id=w.mailbox_id,
        conversation_id=conv,
        connection_generation=1,
        provider_message_id="in-1",
        subject="Re: Quick idea",
        content_text="Sounds good, let's talk",
        received_at=now + timedelta(hours=2),
        classification="HUMAN_REPLY",
    )
    _insert(
        su,
        "inbound_outreach_links",
        id=uuid.uuid4(),
        workspace_id=w.ws,
        mailbox_id=w.mailbox_id,
        inbound_message_id=inbound,
        outbound_message_id=w.message1_id,
        campaign_id=w.campaign_id,
        enrollment_id=w.enrollment_id,
        evidence_type="IN_REPLY_TO",
        confidence="HIGH",
        status="CONFIRMED",
        matched_at=now,
    )
    su.execute("SET session_replication_role = origin")
    return w


def add_viewer(su, w: World) -> uuid.UUID:
    user = uuid.uuid4()
    su.execute("INSERT INTO auth.users (id) VALUES (%s)", [user])
    su.execute("SET session_replication_role = replica")
    _insert(su, "profiles", id=user)
    _insert(
        su, "workspace_memberships", workspace_id=w.ws, user_id=user, role_code="VIEWER"
    )
    su.execute("SET session_replication_role = origin")
    return user


def api(session_factory, w: World, user: uuid.UUID, role: str):
    session = session_factory()
    session.execute(text("SET LOCAL ROLE app_api"))
    set_transaction_context(session, user_id=user, workspace_id=w.ws)
    return session, WorkspaceContext(workspace_id=w.ws, user_id=user, role_code=role)


def service(
    session, settings, fake: FakeSheets, producer: FakeProducer | None = None
) -> SheetSyncService:
    return SheetSyncService(
        session,
        client_factory=lambda _a: fake,
        producer=producer or FakeProducer(),
        settings=settings,
    )


def save(
    session_factory,
    settings,
    w: World,
    fake: FakeSheets,
    *,
    user=None,
    role="MEMBER",
    producer: FakeProducer | None = None,
):
    session, ctx = api(session_factory, w, user or w.member, role)
    try:
        out = service(session, settings, fake, producer).save(
            ctx,
            w.campaign_id,
            SheetSyncSaveIn(
                spreadsheet=f"https://docs.google.com/spreadsheets/d/{SHEET}/edit",
                tab_name="Leads",
                column_mapping=MAPPING,
            ),
        )
        session.commit()
        return out
    finally:
        session.close()


def run(session_factory, settings, w: World, fake: FakeSheets, sync_id):
    session = session_factory()
    try:
        return SheetSyncRunner(
            session, client_factory=lambda _a: fake, settings=settings
        ).run(w.ws, sync_id, f"test-{uuid.uuid4()}")
    finally:
        session.close()


def config(su, w: World) -> dict:
    cur = su.execute(
        "SELECT * FROM public.campaign_sheet_syncs WHERE campaign_id=%s",
        [w.campaign_id],
    )
    row = cur.fetchone()
    return dict(zip([d.name for d in cur.description], row, strict=True)) if row else {}


def make_due(su, w: World) -> None:
    su.execute(
        "UPDATE public.campaign_sheet_syncs SET next_sync_at = now() - interval '1 second' "
        "WHERE campaign_id=%s",
        [w.campaign_id],
    )


def notified(su, w: World) -> list[uuid.UUID]:
    return [
        r[0]
        for r in su.execute(
            "SELECT recipient_user_id FROM public.notifications WHERE workspace_id=%s "
            "AND type='campaign.sheet_sync_failed' ORDER BY created_at",
            [w.ws],
        ).fetchall()
    ]


def fake_tab() -> FakeSheets:
    return FakeSheets(tabs={"Leads": [list(HEADERS)]})


# ---------------------------------------------------------------------------


def test_member_saves_viewer_reads_only_and_other_tenants_are_denied(
    session_factory, su, settings
) -> None:
    w, other = sent_world(su), sent_world(su)
    producer = FakeProducer()
    out = save(session_factory, settings, w, fake_tab(), producer=producer)
    cfg = config(su, w)
    assert (
        cfg["status"] == "ACTIVE"
        and cfg["created_by"] == w.member
        and cfg["campaign_column_header"] == "OUTLY CAMPAIGN"
    )
    assert (
        out.sync is not None
        and out.service_account_email == "robot@p.iam.gserviceaccount.com"
    )
    assert producer.sent == [
        (
            "sheets_sync.run",
            {"workspace_id": str(w.ws), "sync_id": str(cfg["id"])},
            {"queue": "maintenance"},
        )
    ]

    viewer = add_viewer(su, w)
    session, ctx = api(session_factory, w, viewer, "VIEWER")
    try:
        assert (
            service(session, settings, fake_tab()).get(ctx, w.campaign_id).sync.id
            == cfg["id"]
        )
        assert (
            SheetSyncRepository(session).stop(w.ws, w.campaign_id) is None
        )  # RLS: no campaigns.draft
        with pytest.raises(ProgrammingError):
            SheetSyncRepository(session).save_config(
                workspace_id=w.ws,
                campaign_id=w.campaign_id,
                user_id=viewer,
                spreadsheet_id=SHEET,
                tab_name="Leads",
                mapping=MAPPING,
                campaign_header="OUTLY CAMPAIGN",
            )
    finally:
        session.close()
    assert config(su, w)["status"] == "ACTIVE"

    # Another tenant's member: by id, through its own workspace context, sees and changes nothing.
    session, ctx = api(session_factory, other, other.member, "MEMBER")
    try:
        repo = SheetSyncRepository(session)
        assert repo.config(w.ws, w.campaign_id) is None
        assert repo.stop(w.ws, w.campaign_id) is None
        assert repo.make_due_now(w.ws, w.campaign_id) is None
        set_transaction_context(session, workspace_id=w.ws)  # not a member there
        assert repo.config(w.ws, w.campaign_id) is None
        with pytest.raises(AppError) as exc:
            service(session, settings, fake_tab()).get(ctx, w.campaign_id)
        assert exc.value.status_code == 404
    finally:
        session.close()
    assert config(su, w)["status"] == "ACTIVE"

    session, _ = api(session_factory, w, w.member, "MEMBER")
    try:  # the API never touches the worker's lease
        with pytest.raises(ProgrammingError):
            session.execute(
                text(
                    "UPDATE public.campaign_sheet_syncs SET lease_owner='x', "
                    "lease_expires_at=now() WHERE campaign_id=:c"
                ),
                {"c": str(w.campaign_id)},
            )
    finally:
        session.close()


def test_worker_run_writes_rows_then_converges(session_factory, su, settings) -> None:
    w = sent_world(su)
    fake = fake_tab()
    save(session_factory, settings, w, fake)
    sync_id = config(su, w)["id"]
    result = run(session_factory, settings, w, fake, sync_id)
    assert (result.status, result.rows_added, result.rows_updated) == ("ACTIVE", 1, 0)
    rows = fake.tabs["Leads"]
    assert len(rows) == 2 and rows[0][-1] == "OUTLY CAMPAIGN"  # lead1 was never emailed
    assert fake.cell("Leads", 2, "EMAIL") == "lead0@target0.test"
    assert fake.cell("Leads", 2, "STATUS") == "Replied"
    assert fake.cell("Leads", 2, "OPENED") == "Yes"
    assert fake.cell("Leads", 2, "REPLY SUMMARY") == "Sounds good, let's talk"
    assert fake.cell("Leads", 2, "SUBJECT LINE") == "Quick idea for Target0"
    assert fake.cell("Leads", 2, "EMAIL SENT DATE") == "19-Dec-2026"  # campaign tz UTC
    cfg = config(su, w)
    assert (
        cfg["last_row_count"] == 1
        and cfg["lease_owner"] is None
        and cfg["last_synced_at"] is not None
    )
    assert (
        timedelta(seconds=850)
        < cfg["next_sync_at"] - datetime.now(UTC)
        <= timedelta(seconds=900)
    )
    assert (
        run(session_factory, settings, w, fake, sync_id).status == "SKIPPED"
    )  # not due
    make_due(su, w)
    again = run(session_factory, settings, w, fake, sync_id)
    assert (again.rows_added, again.rows_updated) == (0, 0) and len(
        fake.tabs["Leads"]
    ) == 2
    assert (
        su.execute(
            "SELECT count(*) FROM public.campaign_sheet_sync_runs WHERE sync_id=%s",
            [sync_id],
        ).fetchone()[0]
        == 2
    )

    # The worker may not change the mapping (column grants).
    session = session_factory()
    try:
        SheetSyncRepository(session).enter_worker(w.ws)
        with pytest.raises(ProgrammingError):
            session.execute(
                text(
                    "UPDATE public.campaign_sheet_syncs SET column_mapping='{}' WHERE id=:i"
                ),
                {"i": str(sync_id)},
            )
    finally:
        session.close()


def test_not_shared_is_error_with_one_notification_per_incident(
    session_factory, su, settings
) -> None:
    w = sent_world(su)
    fake = fake_tab()
    save(session_factory, settings, w, fake)
    sync_id = config(su, w)["id"]
    fake.fail_with = SheetsError("sheet_not_shared", "Share it with robot@p as Editor.")
    assert run(session_factory, settings, w, fake, sync_id).status == "ERROR"
    cfg = config(su, w)
    assert (
        cfg["status"],
        cfg["last_error_code"],
        cfg["next_sync_at"],
        cfg["failure_count"],
    ) == ("ERROR", "sheet_not_shared", None, 1)  # permanent: waits for the user
    assert sorted(notified(su, w)) == sorted(
        [w.owner, w.manager]
    )  # MANAGER+, not the MEMBER

    make_due(
        su, w
    )  # e.g. "sync now" while still not shared: same incident, no new notification
    run(session_factory, settings, w, fake, sync_id)
    assert len(notified(su, w)) == 2 and config(su, w)["failure_count"] == 2

    fake.fail_with = SheetsError("sheets_unavailable", "busy", transient=True)
    make_due(su, w)
    run(session_factory, settings, w, fake, sync_id)
    cfg = config(su, w)
    assert (
        cfg["status"] == "ERROR" and cfg["next_sync_at"] is not None
    )  # transient: retried
    assert (
        timedelta(minutes=3)
        < cfg["next_sync_at"] - datetime.now(UTC)
        <= timedelta(minutes=4)
    )  # 60 s * 2^2
    assert len(notified(su, w)) == 4  # a new incident (code changed)

    fake.fail_with = None
    make_due(su, w)
    assert run(session_factory, settings, w, fake, sync_id).status == "ACTIVE"
    cfg = config(su, w)
    assert (cfg["status"], cfg["last_error_code"], cfg["failure_count"]) == (
        "ACTIVE",
        None,
        0,
    )


def test_header_removed_needs_mapping_and_tab_missing_is_error(
    session_factory, su, settings
) -> None:
    w = sent_world(su)
    fake = fake_tab()
    save(session_factory, settings, w, fake)
    sync_id = config(su, w)["id"]
    fake.tabs["Leads"][0][HEADERS.index("REPLY SUMMARY")] = "NOTES"
    assert run(session_factory, settings, w, fake, sync_id).status == "NEEDS_MAPPING"
    assert config(su, w)["last_error_code"] == "mapped_header_missing"
    assert len(notified(su, w)) == 2 and fake.tabs["Leads"] == [
        fake.tabs["Leads"][0]
    ]  # nothing written
    session, ctx = api(session_factory, w, w.member, "MEMBER")
    try:
        with pytest.raises(AppError) as exc:
            service(session, settings, fake).sync_now(ctx, w.campaign_id)
        assert exc.value.code == "sheet_sync_needs_mapping"
    finally:
        session.close()

    fake.tabs = {"Renamed": fake.tabs["Leads"]}
    su.execute(
        "UPDATE public.campaign_sheet_syncs SET status='ACTIVE' WHERE id=%s", [sync_id]
    )
    make_due(su, w)
    assert run(session_factory, settings, w, fake, sync_id).status == "ERROR"
    assert config(su, w)["last_error_code"] == "tab_missing"


def test_scheduler_discovers_due_configs_read_only(
    session_factory, su, settings
) -> None:
    w = sent_world(su)
    save(session_factory, settings, w, fake_tab())
    sync_id = config(su, w)["id"]
    session = session_factory()
    try:
        assert (w.ws, sync_id) in SheetSyncRepository(session).find_due(500)
        with pytest.raises(ProgrammingError):
            session.execute(
                text("SELECT spreadsheet_id FROM public.campaign_sheet_syncs")
            )
    finally:
        session.close()
    su.execute(
        "UPDATE public.campaign_sheet_syncs SET lease_owner='w', lease_expires_at=now() + interval '5 minutes' "
        "WHERE id=%s",
        [sync_id],
    )
    session = session_factory()
    try:  # leased (a run in progress): not offered again
        assert (w.ws, sync_id) not in SheetSyncRepository(session).find_due(500)
    finally:
        session.close()


def test_one_run_at_a_time_per_tab(session_factory, su, settings) -> None:
    """Two campaigns writing one tab at once would pick the same empty rows."""
    w = sent_world(su)
    fake = fake_tab()
    save(session_factory, settings, w, fake)
    sync_id = config(su, w)["id"]
    su.execute("SET session_replication_role = replica")
    _insert(
        su,
        "campaign_sheet_syncs",
        id=uuid.uuid4(),
        workspace_id=w.ws,
        campaign_id=uuid.uuid4(),
        spreadsheet_id=SHEET,
        tab_name="Leads",
        column_mapping=MAPPING,
        created_by=w.member,
        lease_owner="other",
        lease_expires_at=datetime.now(UTC) + timedelta(minutes=5),
    )
    su.execute("SET session_replication_role = origin")
    assert run(session_factory, settings, w, fake, sync_id).status == "SKIPPED"
    assert fake.tabs["Leads"] == [HEADERS]
    su.execute(
        "UPDATE public.campaign_sheet_syncs SET lease_owner=NULL, lease_expires_at=NULL "
        "WHERE lease_owner='other'"
    )
    assert run(session_factory, settings, w, fake, sync_id).status == "ACTIVE"


def test_archived_campaign_stops_and_cannot_restart(
    session_factory, su, settings
) -> None:
    w = sent_world(su)
    fake = fake_tab()
    save(session_factory, settings, w, fake)
    sync_id = config(su, w)["id"]
    force_status(su, w, "ARCHIVED")
    session, ctx = api(session_factory, w, w.member, "MEMBER")
    try:
        assert (
            service(session, settings, fake).get(ctx, w.campaign_id).sync.status
            == "STOPPED"
        )
        with pytest.raises(AppError) as exc:
            service(session, settings, fake).sync_now(ctx, w.campaign_id)
        assert exc.value.code == "campaign_not_active"
    finally:
        session.close()
    result = run(session_factory, settings, w, fake, sync_id)
    assert (result.status, result.error_code) == ("STOPPED", "campaign_archived")
    assert config(su, w)["status"] == "STOPPED" and fake.tabs["Leads"] == [
        HEADERS
    ]  # config kept


def test_stop_during_a_run_is_not_overwritten(session_factory, su, settings) -> None:
    w = sent_world(su)
    fake = fake_tab()
    save(session_factory, settings, w, fake)
    sync_id = config(su, w)["id"]

    class StopMidRun(FakeSheets):
        def write_dates(self, *a, **k):
            session, ctx = api(session_factory, w, w.member, "MEMBER")
            try:
                service(session, settings, self).stop(ctx, w.campaign_id)
                session.commit()
            finally:
                session.close()
            super().write_dates(*a, **k)

    racing = StopMidRun(tabs=fake.tabs)
    run(session_factory, settings, w, racing, sync_id)
    cfg = config(su, w)
    assert (
        cfg["status"] == "STOPPED"
        and cfg["lease_owner"] is None
        and cfg["next_sync_at"] is None
    )


def test_deleting_the_campaign_removes_its_sync(uri, su) -> None:
    w = seed_world(su, running=False, enroll_first=False, members=0)
    su.execute("SET session_replication_role = replica")
    sync_id = uuid.uuid4()
    _insert(
        su,
        "campaign_sheet_syncs",
        id=sync_id,
        workspace_id=w.ws,
        campaign_id=w.campaign_id,
        spreadsheet_id=SHEET,
        tab_name="Leads",
        column_mapping={"EMAIL": "email"},
        created_by=w.member,
    )
    now = datetime.now(UTC)
    _insert(
        su,
        "campaign_sheet_sync_runs",
        workspace_id=w.ws,
        sync_id=sync_id,
        started_at=now,
        finished_at=now,
    )
    su.execute("SET session_replication_role = origin")
    conn = psycopg.connect(as_user(uri, MIGRATOR))
    try:
        conn.execute("SET LOCAL ROLE app_api")
        conn.execute("SELECT set_config('app.user_id', %s, true)", [str(w.owner)])
        conn.execute("SELECT set_config('app.workspace_id', %s, true)", [str(w.ws)])
        conn.execute("SELECT public.app_delete_campaign(%s, %s)", [w.ws, w.campaign_id])
        conn.commit()
    finally:
        conn.close()
    assert (
        su.execute(
            "SELECT count(*) FROM public.campaign_sheet_syncs WHERE id=%s", [sync_id]
        ).fetchone()[0]
        == 0
    )
    assert (
        su.execute(
            "SELECT count(*) FROM public.campaign_sheet_sync_runs WHERE sync_id=%s",
            [sync_id],
        ).fetchone()[0]
        == 0
    )


def test_supabase_client_roles_cannot_read(su) -> None:
    for role in ("anon", "authenticated"):
        for table in ("campaign_sheet_syncs", "campaign_sheet_sync_runs"):
            assert not su.execute(
                "SELECT has_any_column_privilege(%s, %s, 'SELECT')",
                [role, f"public.{table}"],
            ).fetchone()[0]


def test_completed_campaign_still_syncs(session_factory, su, settings) -> None:
    w = sent_world(su)
    force_status(su, w, "COMPLETED")
    fake = fake_tab()
    save(session_factory, settings, w, fake)  # D4 (amended): COMPLETED may start a sync
    result = run(session_factory, settings, w, fake, config(su, w)["id"])
    assert (result.status, result.rows_added) == ("ACTIVE", 1)


def test_only_human_replies_count(session_factory, su, settings) -> None:
    w = sent_world(su)
    su.execute(
        "UPDATE public.inbound_messages SET classification='OUT_OF_OFFICE' WHERE workspace_id=%s",
        [w.ws],
    )
    fake = fake_tab()
    save(session_factory, settings, w, fake)
    run(session_factory, settings, w, fake, config(su, w)["id"])
    assert fake.cell("Leads", 2, "STATUS") == "Opened"
    assert fake.cell("Leads", 2, "REPLIED") == "No"
    assert fake.cell("Leads", 2, "REPLY SUMMARY") == ""


def test_custom_field_keys_of_enrolled_leads(session_factory, su, settings) -> None:
    w, other = sent_world(su), sent_world(su)
    su.execute(
        "UPDATE public.leads SET custom_fields=%s::jsonb WHERE id=%s",
        ['{"company_size": "50", "company_country": "IN"}', w.lead_ids[0]],
    )
    su.execute(
        "UPDATE public.leads SET custom_fields='{\"not_enrolled\": 1}'::jsonb WHERE id=%s",
        [w.lead_ids[1]],
    )
    su.execute(
        "UPDATE public.leads SET custom_fields='{\"other_tenant\": 1}'::jsonb WHERE id=%s",
        [other.lead_ids[0]],
    )
    viewer = add_viewer(su, w)
    session, ctx = api(session_factory, w, viewer, "VIEWER")
    try:
        keys = service(session, settings, fake_tab()).custom_fields(ctx, w.campaign_id)
    finally:
        session.close()
    assert keys == ["company_country", "company_size"]
