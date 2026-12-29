"""I-117: the CSV export of Campaign -> Activity. REAL PostgreSQL, through the API as
app_api. No email is sent.
"""

# ruff: noqa: E402, E501, F811 -- imports follow importorskip; long lines are SQL; fixtures.
from __future__ import annotations

import csv
import io
import time
import tracemalloc
from datetime import UTC, date, datetime, timedelta
from urllib.parse import unquote

import pytest

pytest.importorskip("pgserver")
psycopg = pytest.importorskip("psycopg")

from fastapi.testclient import TestClient

from app.api.deps import WorkspaceContext, get_verified_principal
from app.core.auth import AuthenticatedPrincipal
from app.core.config import reset_settings_cache
from app.main import create_app
from app.modules.analytics.activity import CampaignActivityService
from app.modules.analytics.export import (
    FETCH_ROWS,
    MEMORY_BYTES,
    CampaignActivityExportService,
    cell,
    export_filename,
    timezone_label,
)
from app.modules.analytics.schemas import ActivityExportFormat, CampaignActivityType
from app.modules.inbox.repository import InboxRepository
from app.modules.leads.activity import LeadActivityService
from app.modules.leads.normalization import spaced_phone
from app.modules.safety.bounce_reasons import describe_bounce
from tests.support.real_pg import MIGRATOR, as_user, throwaway_database
from tests.test_metrics_i112_real_db import Outreach, campaign
from tests.test_tracking_real_db import (  # noqa: F401 -- fixtures
    as_api,
    engine,
    session_factory,
    su,
)

pytestmark = pytest.mark.filterwarnings("ignore")

MINUTE, HOUR, DAY = timedelta(minutes=1), timedelta(hours=1), timedelta(days=1)
# 23:45 in UTC is already the next day in Kolkata.
SENT = datetime(2026, 12, 20, 23, 45, tzinfo=UTC)
PER_STEP_COLUMNS = [
    "Campaign", "Step", "Step Subject", "Lead Email", "First Name", "Last Name", "Company", "Job Title", "Phone",
    "Sender Mailbox", "Status", "Sent At (IST)", "Opened", "First Opened At (IST)", "Open Count",
    "Replied", "Replied At (IST)", "Reply Type", "Bounced", "Bounced At (IST)", "Bounce Type", "Bounce Reason",
    "Unsubscribed", "Unsubscribed At (IST)", "Lead Campaign Status",
]  # fmt: skip


@pytest.fixture(scope="module")
def uri():
    with throwaway_database(supabase_like=True) as value:
        yield value


@pytest.fixture()
def client(uri, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", as_user(uri, MIGRATOR))
    monkeypatch.setenv("OPEN_TRACKING_ENABLED", "true")
    monkeypatch.setenv("TRACKING_SIGNING_KEY", "k" * 40)
    monkeypatch.setenv("TRACKING_BASE_URL", "https://api.example.test")
    reset_settings_cache()
    app = create_app()

    def as_member(o: Outreach) -> TestClient:
        app.dependency_overrides[get_verified_principal] = lambda: AuthenticatedPrincipal(user_id=o.w.member, email=None)
        return TestClient(app, raise_server_exceptions=False)

    yield as_member
    reset_settings_cache()


def outreach(su, members: int = 8, timezone: str = "Asia/Kolkata") -> Outreach:
    o = Outreach(su, members=members)
    o.connect(o.mailbox)
    o.set("UPDATE public.campaign_settings_versions SET timezone=%s WHERE workspace_id=%s", timezone, o.ws)
    return o


def finish(o: Outreach, message, status: str, reason: str | None) -> None:
    o.set("UPDATE public.messages SET status=%s, terminal_reason=%s WHERE id=%s", status, reason, message)


def download(client, o: Outreach, *, campaign_id=None, **params):
    return client(o).post(
        f"/api/v1/workspaces/{o.ws}/analytics/campaigns/{campaign_id or o.campaign}/activity/export", params=params
    )


def rows_of(response) -> list[dict[str, str]]:
    assert response.status_code == 200, response.text
    return list(csv.DictReader(io.StringIO(response.content.decode("utf-8-sig"), newline="")))


def export(client, o: Outreach, **params) -> list[dict[str, str]]:
    return rows_of(download(client, o, **params))


# ----------------------------------------------------------------- formatting


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, ""), ("", ""), (3, "3"), ("Priya", "Priya"), ("राहुल ₹500", "राहुल ₹500"),
        ("=1+1", "'=1+1"), ("+cmd", "'+cmd"), ("-2", "'-2"), ("@SUM(A1)", "'@SUM(A1)"), ("\tx", "'\tx"), ("\rx", "'\rx"), ("\nx", "'\nx"),
        # Excel would show these as 9.19877E+11, or lose the leading zero.
        ("+919876543210", "'+919876543210"), ("919876543210", "'919876543210"), ("09876543210", "'09876543210"),
        ("+91 98765 43210", "+91 98765 43210"), ("+1 650 253 0000 ext 12", "+1 650 253 0000 ext 12"), ("+1 +cmd", "'+1 +cmd"), ("42", "42"), ("5550100", "5550100"), ("0", "0"),
    ],
)  # fmt: skip
def test_a_cell_is_safe_in_excel(value, expected) -> None:
    assert cell(value) == expected


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        (None, ""), ("", ""), ("+919800000001", "+91 98000 00001"), ("098000 00001", "+91 98000 00001"),
        ("+16502530000", "+1 650 253 0000"), ("+44 20 7946 0958", "+44 20 7946 0958"), ("+1 650-253-0000 x12", "+1 650 253 0000 ext 12"),
        # Not real numbers: kept, but still text to Excel.
        ("+91123", "+91 123"), ("1234567890123", "12345678 90123"), ("+999123456789", "+9991234 56789"), ("12-05-20", "12 05 20"),
        ("12/05/2020", "12 05 2020"), ("0001", "0 001"), ("7", "7"), ("ask Ravi", "ask Ravi"),
        # Never a formula, and never an apostrophe.
        ("=1+1", "1 +1"), ("-98", "9 8"), ("@SUM(A1)", "SUM A1"), ("+cmd|' /C calc'!A0", "cmd| C calc A0"), ("+1+1", "1 +1"),
    ],
)  # fmt: skip
def test_a_phone_is_text_without_an_apostrophe(stored, expected) -> None:
    shown = spaced_phone(stored, "IN")
    assert shown == expected
    assert cell(shown) == shown


def test_file_name_has_safe_characters_only() -> None:
    day = datetime(2026, 12, 29).date()
    assert export_filename("Q4 Outreach", day) == "Q4 Outreach - Activity - 2026-12-29.csv"
    assert export_filename('a/b\\c:d*e?"f<g>h|i\r\n', day) == "a b c d e f g h i - Activity - 2026-12-29.csv"
    assert export_filename("हिन्दी अभियान", day) == "हिन्दी अभियान - Activity - 2026-12-29.csv"
    assert export_filename("../..", day) == "Campaign - Activity - 2026-12-29.csv"


def test_timezone_label_never_changes_with_the_season() -> None:
    assert timezone_label("Asia/Kolkata") == "IST"
    assert timezone_label("UTC") == "UTC"
    assert timezone_label("Europe/Paris") == "Europe/Paris"  # CET, then CEST
    assert timezone_label("Asia/Jerusalem") == "Asia/Jerusalem"  # another "IST"
    assert timezone_label("Asia/Dubai") == "Asia/Dubai"  # its abbreviation is "+04"


@pytest.mark.parametrize(
    ("bounce_type", "code", "detail", "expected"),
    [
        ("HARD", "5.1.1", "smtp; 550 5.1.1 No such user", "Address does not exist (550 5.1.1)"),
        ("HARD", "5.4.1", "550 5.4.1 Recipient address rejected: Access denied", "Address does not exist (550 5.4.1)"),
        ("HARD", "5.7.1", "550 5.7.1 blocked by policy", "Rejected by recipient policy (550 5.7.1)"),
        ("HARD", "5.2.2", None, "Mailbox full (5.2.2)"),
        ("SOFT", "4.2.2", "452 4.2.2 The email account is over quota", "Mailbox full (452 4.2.2)"),
        ("HARD", "5.1.2", None, "Domain has no mail server (5.1.2)"),
        ("HARD", "5.1.10", "556 5.1.10 Domain has null MX", "Domain has no mail server (556 5.1.10)"),
        ("HARD", "5.1.10", "550 5.1.10 RESOLVER.ADR.RecipientNotFound", "Address does not exist (550 5.1.10)"),
        ("SOFT", "4.4.1", None, "Temporary delivery problem (4.4.1)"),
        ("HARD", None, None, "Rejected by the recipient's server"),
    ],
)
def test_bounce_reason_is_readable(bounce_type, code, detail, expected) -> None:
    assert describe_bounce(bounce_type, code, detail) == expected


# -------------------------------------------------------------------- content


def test_one_row_per_lead_per_step(client, su) -> None:
    o = outreach(su)
    o.set("UPDATE public.leads SET first_name='Zoë', last_name='Iyer, Jr', company='₹upee \"Co\"', title='=HYPERLINK(1)', phone='+919876543210' WHERE id=%s", o.w.lead_ids[0])
    e = o.enroll(0)
    first = o.email(e, SENT)
    o.email(e, SENT + 3 * DAY, step=o.w.step2)
    o.email(e, SENT, purpose="CONTROLLED_TEST")  # Send test: never exported
    o.open(first, SENT + HOUR)
    response = download(client, o)
    raw = response.content
    assert raw.startswith(b"\xef\xbb\xbf") and raw.count(b"\xef\xbb\xbf") == 1
    assert raw.endswith(b"\r\n") and raw.count(b"\n") == raw.count(b"\r\n") == 3
    assert '"₹upee ""Co"""'.encode() in raw and b'"Iyer, Jr"' in raw
    assert response.headers["content-type"] == "text/csv; charset=utf-8"
    assert "Outbound - Activity - " in unquote(response.headers["content-disposition"])

    one, two = rows_of(response)
    assert list(one) == PER_STEP_COLUMNS
    assert one == {
        "Campaign": "Outbound", "Step": "Step 1", "Step Subject": "Quick idea", "Lead Email": "lead0@target0.test",
        "First Name": "Zoë", "Last Name": "Iyer, Jr", "Company": '₹upee "Co"', "Job Title": "'=HYPERLINK(1)", "Phone": "+91 98765 43210",
        "Sender Mailbox": "sender@acme.test", "Status": "Opened",
        "Sent At (IST)": "2026-12-21 05:15",
        "Opened": "Yes", "First Opened At (IST)": "2026-12-21 06:15", "Open Count": "1",
        "Replied": "No", "Replied At (IST)": "", "Reply Type": "", "Bounced": "No", "Bounced At (IST)": "", "Bounce Type": "",
        "Bounce Reason": "", "Unsubscribed": "No", "Unsubscribed At (IST)": "", "Lead Campaign Status": "Active",
    }  # fmt: skip
    # The wait between the emails is not a step for the user.
    assert (two["Step"], two["Status"], two["Opened"], two["Open Count"]) == ("Step 2", "Sent", "No", "0")


def test_status_priority(client, su) -> None:
    o = outreach(su, members=6)
    mail = []
    for i in range(6):
        e = o.enroll(i)
        m = o.email(e, SENT)
        mail.append((e, m))
    # Each lead has everything the next one has, and one thing more important.
    for _, m in mail[:5]:
        o.open(m, SENT + HOUR)
    for e, _ in mail[:3]:
        o.unsubscribe(e, SENT + 2 * HOUR)
    for _, m in mail[:2]:
        o.bounce(m, SENT + MINUTE)
    o.answer(mail[0][1], mail[0][0], SENT + 3 * HOUR)
    o.bounce(mail[3][1], SENT + MINUTE, "SOFT")  # not a bounce in any Outly number
    rows = export(client, o)
    assert [r["Status"] for r in rows] == ["Replied", "Bounced", "Unsubscribed", "Opened", "Opened", "Sent"]
    assert (rows[3]["Bounced"], rows[3]["Bounced At (IST)"], rows[3]["Bounce Type"]) == ("No", "", "Soft")
    assert rows[3]["Bounce Reason"] == "Temporary delivery problem"


@pytest.mark.parametrize("fmt", ["per_step", "per_lead"])
def test_only_sent_emails_are_exported(client, su, fmt) -> None:
    o = outreach(su, members=8)
    unsent = [("SCHEDULED", None), ("PLANNED", None), ("SKIPPED", "hard_bounce"), ("FAILED", "retry_deadline_exceeded"),
              ("CANCELLED", "recipient_replied"), ("UNKNOWN_OUTCOME", None)]  # fmt: skip
    for i, (status, reason) in enumerate(unsent):
        finish(o, o.email(o.enroll(i), SENT, status="SCHEDULED"), status, reason)
    assert export(client, o, format=fmt) == []
    # Step 1 went out, step 2 did not.
    e = o.enroll(6)
    o.email(e, SENT)
    finish(o, o.email(e, SENT + DAY, step=o.w.step2, status="SCHEDULED"), "FAILED", "retry_deadline_exceeded")
    [row] = export(client, o, format=fmt)
    assert row["Lead Email"] == "lead6@target6.test"
    if fmt == "per_step":
        assert (row["Step"], row["Status"]) == ("Step 1", "Sent")
    else:
        assert (row["Step 1 Status"], row["Step 2 Status"]) == ("Sent", "")
    # A filter picks among sent emails: a failed one selects nothing.
    assert export(client, o, format=fmt, type="FAILED") == []
    assert len(export(client, o, format=fmt, type="SENT")) == 1


def test_a_reply_belongs_to_the_step_it_answered(client, su) -> None:
    o = outreach(su, members=3)
    pairs = []
    for i in range(3):
        e = o.enroll(i)
        pairs.append((e, o.email(e, SENT), o.email(e, SENT + 3 * DAY, step=o.w.step2)))
    late = SENT + 4 * DAY
    o.answer(pairs[0][1], pairs[0][0], late)  # answers step 1, after step 2 went out
    o.answer(pairs[1][2], pairs[1][0], late, kind="OUT_OF_OFFICE")
    o.answer(pairs[1][2], pairs[1][0], late + HOUR, kind=None)  # stored before classification: a person
    o.answer(pairs[2][1], pairs[2][0], late, kind="AUTOMATED")
    o.answer(pairs[2][2], pairs[2][0], late, kind="OUT_OF_OFFICE")
    o.answer(pairs[2][2], pairs[2][0], late, matched=False)
    got = [(r["Step"], r["Status"], r["Replied"], r["Replied At (IST)"], r["Reply Type"]) for r in export(client, o)]
    assert got == [
        ("Step 1", "Replied", "Yes", "2026-12-25 05:15", "Human"),
        ("Step 2", "Sent", "No", "", ""),
        ("Step 1", "Sent", "No", "", ""),
        ("Step 2", "Replied", "Yes", "2026-12-25 06:15", "Human"),
        ("Step 1", "Sent", "No", "", "Automatic"),
        ("Step 2", "Sent", "No", "", "Out of office"),
    ]


def test_an_unsubscribe_belongs_to_the_last_email_before_it(client, su) -> None:
    o = outreach(su, members=3)
    e = o.enroll(0)
    o.email(e, SENT)
    o.email(e, SENT + 3 * DAY, step=o.w.step2)
    o.unsubscribe(e, SENT + DAY)
    early = o.enroll(1)  # recorded a moment before the first email was accepted
    o.email(early, SENT)
    o.unsubscribe(early, SENT - MINUTE)
    unsent = o.enroll(2)  # through another campaign, before anything was sent
    finish(o, o.email(unsent, SENT, status="SCHEDULED"), "SKIPPED", "unsubscribed")
    o.unsubscribe(unsent, SENT)
    got = [(r["Step"], r["Status"], r["Unsubscribed"], r["Unsubscribed At (IST)"]) for r in export(client, o)]
    assert got == [
        ("Step 1", "Unsubscribed", "Yes", "2026-12-22 05:15"),
        ("Step 2", "Sent", "No", ""),
        ("Step 1", "Unsubscribed", "Yes", "2026-12-21 05:14"),
    ]
    assert len(export(client, o, type="UNSUBSCRIBED")) == 2


def test_a_deleted_lead_has_no_personal_data(client, su) -> None:
    o = outreach(su, members=3)
    mails = [o.email(o.enroll(i), SENT) for i in range(3)]
    o.set("UPDATE public.messages SET content_subject='For Lead0 of Target0' WHERE id=ANY(%s)", mails[:2])
    o.set("UPDATE public.leads SET erased_at=now(), last_name='Secret', phone='+15550100' WHERE id=%s", o.w.lead_ids[0])
    # Erased with the campaign: the lead itself still exists.
    o.set("UPDATE public.campaign_enrollments SET frozen_destination='erased-' || id || '@erased.invalid' WHERE lead_id=%s", o.w.lead_ids[1])
    for fmt in ("per_step", "per_lead"):
        response = download(client, o, format=fmt)
        kept, *deleted = rows_of(response)
        assert kept["Lead Email"] == "lead2@target2.test"
        assert [r["Lead Email"] for r in deleted] == ["Deleted lead"] * 2
        for r in deleted:
            assert {r["First Name"], r["Last Name"], r["Company"], r["Job Title"], r["Phone"], r.get("Step Subject", "")} == {""}
        for secret in (b"lead0", b"Lead0", b"Lead1", b"Target1", b"Secret", b"5550100", b"erased.invalid"):
            assert secret not in response.content


def test_one_row_per_lead(client, su) -> None:
    o = outreach(su, members=3)
    a, b, c = (o.enroll(i) for i in range(3))
    first = o.email(a, SENT)
    second = o.email(a, SENT + 3 * DAY, step=o.w.step2)
    o.open(first, SENT + HOUR)
    o.answer(second, a, SENT + 4 * DAY)
    o.bounce(o.email(b, SENT), SENT + MINUTE)
    o.email(c, SENT, status="SCHEDULED")  # nothing sent: no row
    o.set("UPDATE public.campaign_enrollments SET state='STOPPED', stop_reason='REPLIED', next_step_id=NULL WHERE id=%s", a)
    rows = export(client, o, format="per_lead")
    assert list(rows[0]) == [
        "Campaign", "Lead Email", "First Name", "Last Name", "Company", "Job Title", "Phone", "Sender Mailbox",
        "Step 1 Status", "Step 2 Status", "Replied", "Bounced", "Unsubscribed", "Lead Campaign Status",
    ]  # fmt: skip
    got = [tuple(r[k] for k in ("Lead Email", "Step 1 Status", "Step 2 Status", "Replied", "Bounced", "Unsubscribed", "Lead Campaign Status")) for r in rows]
    assert got == [
        ("lead0@target0.test", "Opened", "Replied", "Yes", "No", "No", "Stopped: replied"),
        ("lead1@target1.test", "Bounced", "", "No", "Yes", "No", "Active"),
    ]


def test_the_activity_filters_apply(client, su) -> None:
    o = outreach(su, members=4)
    es = [o.enroll(i) for i in range(4)]
    firsts = [o.email(e, SENT + i * DAY) for i, e in enumerate(es[:3])]
    o.email(es[0], SENT + 5 * DAY, step=o.w.step2)
    o.email(es[3], SENT, status="SCHEDULED")
    o.bounce(firsts[1], SENT + DAY + MINUTE)
    o.answer(firsts[0], es[0], SENT + 6 * DAY)
    o.unsubscribe(es[2], SENT + 7 * DAY)
    o.set("UPDATE public.messages m SET frozen_destination=e.frozen_destination FROM public.campaign_enrollments e WHERE e.id=m.enrollment_id AND m.campaign_id=%s", o.campaign)

    def who(**filters) -> list[tuple[str, str]]:
        return [(r["Lead Email"][:5], r["Step"]) for r in export(client, o, **filters)]

    assert len(who()) == 4
    assert who(type="BOUNCED") == [("lead1", "Step 1")]
    assert who(type="REPLIED") == [("lead0", "Step 1")]
    assert who(type="UNSUBSCRIBED") == [("lead2", "Step 1")]
    assert who(status="ERROR") == [("lead1", "Step 1")]
    assert who(q="LEAD0@") == [("lead0", "Step 1"), ("lead0", "Step 2")]
    assert who(q="nobody") == []
    # A summary of half a lead would mislead: the whole lead, if any of it matches.
    [lead] = export(client, o, format="per_lead", type="REPLIED")
    assert (lead["Step 1 Status"], lead["Step 2 Status"]) == ("Replied", "Sent")
    assert who(type="SENT", start_date="2026-12-26", end_date="2026-12-26") == [("lead0", "Step 2")]
    assert who(type="SENT", start_date="2026-12-25", end_date="2026-12-25") == []
    assert download(client, o, start_date="yesterday").status_code == 422


def test_the_numbers_are_the_ones_of_campaign_analytics(client, session_factory, su) -> None:
    o = outreach(su)
    es = [o.enroll(i) for i in range(8)]
    mails = [o.email(e, SENT) for e in es]
    for m in mails[:5]:
        o.open(m, SENT + HOUR)
    o.open(mails[5], SENT + HOUR, person=False)  # a scanner
    o.answer(mails[0], es[0], SENT + DAY)
    o.answer(mails[1], es[1], SENT + DAY, kind="OUT_OF_OFFICE")
    o.bounce(mails[6], SENT + MINUTE)
    o.bounce(mails[7], SENT + MINUTE, "SOFT")
    o.unsubscribe(es[2], SENT + DAY)
    totals = campaign(session_factory, o).totals
    rows = export(client, o)

    def yes(column: str) -> int:
        return sum(r[column] == "Yes" for r in rows)

    assert (yes("Opened"), yes("Replied"), yes("Bounced"), yes("Unsubscribed")) == (
        totals.opens, totals.replies, totals.bounces, totals.unsubscribes,
    ) == (5, 1, 1, 1)  # fmt: skip


def test_times_are_in_the_timezone_of_the_campaign(client, su) -> None:
    o = outreach(su, members=1, timezone="America/New_York")
    o.email(o.enroll(0), SENT)
    [row] = export(client, o)
    assert row["Sent At (America/New_York)"] == "2026-12-20 18:45"


# ---------------------------------------------------------------- permissions


def test_another_workspace_cannot_export(client, su) -> None:
    ours, theirs = outreach(su, members=1), outreach(su, members=1)
    theirs.email(theirs.enroll(0), SENT)
    # Their campaign through our workspace, and their workspace itself.
    assert download(client, ours, campaign_id=theirs.campaign).status_code == 404
    path = f"/api/v1/workspaces/{theirs.ws}/analytics/campaigns/{theirs.campaign}/activity/export"
    assert client(ours).post(path).status_code == 404
    assert su.execute("SELECT count(*) FROM public.audit_events WHERE action='campaign.activity_exported' AND workspace_id IN (%s, %s)", [ours.ws, theirs.ws]).fetchone()[0] == 0


def test_the_export_is_audited_without_lead_data(client, su) -> None:
    o = outreach(su, members=2)
    for i in range(2):
        e = o.enroll(i)
        o.email(e, SENT)
        o.email(e, SENT + DAY, step=o.w.step2)
    export(client, o, q="quick")
    export(client, o, format="per_lead")
    rows = su.execute(
        "SELECT actor_id, target_type, target_id, after_state FROM public.audit_events WHERE workspace_id=%s AND action='campaign.activity_exported' ORDER BY recorded_at", [o.ws]
    ).fetchall()
    who = (o.w.member, "campaign", o.campaign)
    assert [tuple(r) for r in rows] == [(*who, {"rows": 4, "format": "per_step"}), (*who, {"rows": 2, "format": "per_lead"})]


def activity(session_factory, o: Outreach, **filters):
    with session_factory() as session:
        as_api(session, o.w)
        context = WorkspaceContext(workspace_id=o.ws, user_id=o.w.owner, role_code="OWNER")
        return CampaignActivityService(session).get_activity(context, o.campaign, **filters)


def test_a_day_is_a_day_of_the_campaign(client, session_factory, su) -> None:
    """00:00, 05:29 and 23:59 in India are the 21st there; 23:59 on the 20th and 00:00
    on the 22nd are not, although UTC puts three of the five on other days."""
    o = outreach(su, members=5)
    midnight = datetime(2026, 12, 20, 18, 30, tzinfo=UTC)  # 21 December 00:00 in India
    times = [midnight - MINUTE, midnight, midnight + 5 * HOUR + 29 * MINUTE, midnight + DAY - MINUTE, midnight + DAY]
    for i, at in enumerate(times):
        o.email(o.enroll(i), at)
    day = date(2026, 12, 21)
    page = activity(session_factory, o, start_date=day, end_date=day)
    assert [i.occurred_at for i in page.items] == [times[3], times[2], times[1]]
    assert page.counts_by_type["SENT"] == 3 and page.timezone == "Asia/Kolkata"
    rows = export(client, o, start_date="2026-12-21", end_date="2026-12-21")
    assert [r["Sent At (IST)"] for r in rows] == ["2026-12-21 00:00", "2026-12-21 05:29", "2026-12-21 23:59"]
    assert len(activity(session_factory, o, start_date=day).items) == 4
    assert len(activity(session_factory, o, end_date=day).items) == 4
    # Without a timezone of its own the campaign has the workspace's.
    o.set("UPDATE public.campaigns SET current_settings_id=NULL, status='DRAFT', planning_status='PENDING', activation_id=NULL, activated_sequence_id=NULL, activated_audience_id=NULL WHERE id=%s", o.campaign)
    o.set("""UPDATE public.workspaces SET defaults='{"timezone": "America/New_York"}' WHERE id=%s""", o.ws)
    page = activity(session_factory, o, start_date=day, end_date=day)
    assert page.timezone == "America/New_York" and [i.occurred_at for i in page.items] == [times[4], times[3]]


def test_step_n_is_the_nth_email_everywhere(client, session_factory, su) -> None:
    """The sequence is email, wait, email: the second email is Step 2, not 3."""
    o = outreach(su, members=1)
    e = o.enroll(0)
    o.email(e, SENT)
    second = o.email(e, SENT + DAY, step=o.w.step2)
    o.open(second, SENT + DAY + HOUR)
    o.bounce(second, SENT + DAY + HOUR)
    talk = o.answer(second, e, SENT + 2 * DAY)
    o.unsubscribe(e, SENT + 3 * DAY)
    steps = {i.type.value: i.step_position for i in activity(session_factory, o).items if i.type != "SENT"}
    assert steps == {"OPENED": 2, "BOUNCED": 2, "REPLIED": 2, "UNSUBSCRIBED": None}
    assert [i.step_position for i in activity(session_factory, o, activity_type=CampaignActivityType.SENT).items] == [2, 1]
    assert [r["Step"] for r in export(client, o)] == ["Step 1", "Step 2"]
    assert [s.position for s in campaign(session_factory, o).steps] == [1, 2]
    with session_factory() as session:
        as_api(session, o.w)
        context = WorkspaceContext(workspace_id=o.ws, user_id=o.w.owner, role_code="OWNER")
        lead = LeadActivityService(session).get_activity(context, o.w.lead_ids[0])
        assert {i.sequence_step_position for i in lead.items if i.kind != "EMAIL_SENT"} <= {2, None}
        assert sorted(i.sequence_step_position for i in lead.items if i.kind == "EMAIL_SENT") == [1, 2]
        conversation = InboxRepository(session).get_conversation(o.ws, talk)
        assert {m.sequence_step_position for m in conversation.messages} == {2}


def test_the_page_knows_whether_there_is_something_to_export(session_factory, su) -> None:
    o = outreach(su, members=1)

    def has_sent_emails() -> bool:
        with session_factory() as session:
            as_api(session, o.w)
            context = WorkspaceContext(workspace_id=o.ws, user_id=o.w.member, role_code="MEMBER")
            page = CampaignActivityService(session).get_activity(context, o.campaign)
            return page.has_sent_emails

    e = o.enroll(0)
    o.email(e, SENT, status="SCHEDULED")
    assert has_sent_emails() is False
    o.email(e, SENT, step=o.w.step2)
    assert has_sent_emails() is True


# ----------------------------------------------------------------------- size


def test_a_large_campaign_is_not_held_in_memory(client, session_factory, su) -> None:
    o = outreach(su, members=1)
    template = o.email(o.enroll(0), SENT)
    n = 12_000
    su.execute("SET session_replication_role = replica")
    su.execute("CREATE TEMP TABLE big AS SELECT i, gen_random_uuid() AS lead, gen_random_uuid() AS enr, gen_random_uuid() AS addr FROM generate_series(1, %s) i", [n])
    for table, sets in (
        ("leads", "id=lead, original_address='big'||i||'@big.test', canonical_address='big'||i||'@big.test'"),
        ("campaign_enrollments", "id=enr, lead_id=lead, address_id=addr, audience_member_id=gen_random_uuid(), frozen_destination='big'||i||'@big.test'"),
        ("messages", "id=gen_random_uuid(), enrollment_id=enr, address_id=addr, rfc_message_id=NULL"),
    ):
        columns = [r[0] for r in su.execute("SELECT column_name FROM information_schema.columns WHERE table_schema='public' AND table_name=%s AND is_generated='NEVER'", [table]).fetchall()]
        new = dict(part.split("=", 1) for part in sets.split(", "))
        source = {"leads": o.w.lead_ids[0], "messages": template}.get(table) or su.execute("SELECT enrollment_id FROM public.messages WHERE id=%s", [template]).fetchone()[0]
        select = ", ".join(new.get(c, f"t.{c}") for c in columns)
        su.execute(f"INSERT INTO public.{table} ({', '.join(columns)}) SELECT {select} FROM public.{table} t, big WHERE t.id=%s", [source])
    su.execute("DROP TABLE big")
    su.execute("SET session_replication_role = origin")
    su.execute("ANALYZE")

    with session_factory() as session:
        as_api(session, o.w)
        context = WorkspaceContext(workspace_id=o.ws, user_id=o.w.owner, role_code="OWNER")
        tracemalloc.start()
        result = CampaignActivityExportService(session).export(context, o.campaign, format=ActivityExportFormat.PER_STEP)
        peak = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
        size = result.file.seek(0, io.SEEK_END)
        assert result.rows == n + 1
        assert size > MEMORY_BYTES  # so it went to disk
        assert FETCH_ROWS < n
        assert peak < 12_000_000
        result.file.close()

    assert len(export(client, o)) == n + 1
    assert len(export(client, o, format="per_lead")) == n + 1
    # The filtered queries stay set-based: no lookup per lead that grows with the campaign.
    started = time.perf_counter()
    assert len(export(client, o, type="SENT", q="x@target")) == n + 1
    assert len(export(client, o, format="per_lead", type="SENT")) == n + 1
    assert time.perf_counter() - started < 30


def test_opens_are_blank_when_they_are_not_tracked(client, su, monkeypatch) -> None:
    o = outreach(su, members=1)
    monkeypatch.setenv("OPEN_TRACKING_ENABLED", "false")
    reset_settings_cache()
    o.email(o.enroll(0), SENT)
    [row] = export(client, o)
    assert (row["Status"], row["Opened"], row["Open Count"]) == ("Sent", "", "")
