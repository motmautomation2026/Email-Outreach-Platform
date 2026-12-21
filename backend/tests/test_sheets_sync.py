"""Google Sheets sync (ADR-0024): matcher, row builder, differ, writer, client.

No network: an in-memory FakeSheets, and httpx.MockTransport for the REST client.
"""

# ruff: noqa: E501

from __future__ import annotations

import base64
import json
import logging
import random
import uuid
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import SecretStr

from app.core.config import Settings
from app.modules.sheets_sync.catalogue import (
    FIELDS,
    TEAM,
    column_letter,
    mapping_problems,
    normalize,
    parse_spreadsheet_id,
    suggest_mapping,
)
from app.modules.sheets_sync.differ import build_layout, diff
from app.modules.sheets_sync.google_client import (
    HttpSheetsClient,
    SheetsError,
    load_service_account,
)
from app.modules.sheets_sync.rows import (
    LeadFacts,
    build_row,
    date_serial,
    field_value,
)
from app.modules.sheets_sync.service import NeedsMapping, sync_tab
from tests.support.fake_sheets import FakeSheets

# The owner's sample tab: its 32 headers in the owner's order (2026-12-19).
SAMPLE = [
    "STATUS",
    "EMAIL",
    "FULL NAME",
    "USER SOCIAL",
    "JOB POSITION",
    "COUNTRY",
    "LOCATION",
    "INDUSTRY",
    "COMPANY NAME",
    "COMPANY URL",
    "SOCIAL LINK",
    "COMPANY SIZE",
    "COMPANY COUNTRY",
    "COMPANY LOCATION",
    "STATE",
    "CITY",
    "ACTION TYPE",
    "EMAIL SENT DATE",
    "SUBJECT LINE",
    "OPENED",
    "CLICKED",
    "REPLIED",
    "REPLY SUMMARY",
    "COMMENTS",
    "LAST ACTIVITY DATE",
    "FOLLOW-UP DATE",
    "EXECUTIVE",
    "SOURCE",
    "DEAL VALUE (EST.)",
    "CUSTOMER REQUIREMENT",
    "QUAL STATUS",
    "QUAL REASON",
]
TEAM_HEADERS = [
    "COMMENTS",
    "FOLLOW-UP DATE",
    "EXECUTIVE",
    "DEAL VALUE (EST.)",
    "CUSTOMER REQUIREMENT",
    "QUAL STATUS",
    "QUAL REASON",
]
UTC_TZ = ZoneInfo("UTC")
CAMPAIGN = uuid.UUID("abcd1234-0000-0000-0000-000000000001")
OTHER = uuid.UUID("ffff9999-0000-0000-0000-000000000002")
SHEET = "1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"
T0 = datetime(2026, 12, 19, 10, 0, tzinfo=UTC)


def lead(i: int, **kw) -> LeadFacts:
    return LeadFacts(
        email=f"Lead{i}@Target.test",
        first_sent_at=T0,
        first_name=f"Lead{i}",
        last_name="Smith",
        company=f"Target{i}",
        subject=f"Hi {i}",
        **kw,
    )


# -- matcher -------------------------------------------------------------------------


def test_auto_match_owner_sample() -> None:
    assert len(SAMPLE) == 32
    mapping = suggest_mapping(SAMPLE)
    assert {h: mapping[h] for h in FIELDS.values()} == {h: f for f, h in FIELDS.items()}
    assert all(mapping[h] == TEAM for h in TEAM_HEADERS)
    assert [h for h, v in mapping.items() if v is None] == [
        "COMPANY SIZE",
        "COMPANY COUNTRY",
        "COMPANY LOCATION",
    ]
    assert mapping_problems(mapping) == []  # unmapped columns never fail


def test_normalization_ignores_case_spaces_punctuation_and_parentheses() -> None:
    assert normalize("  e-mail ") == normalize("EMAIL")
    assert normalize("Deal value (est)") == normalize("DEAL VALUE (EST.)")
    mapping = suggest_mapping(
        ["  Email ", "full_name", "Job Position:", "deal value", "Notes", ""]
    )
    assert mapping == {
        "  Email ": "email",
        "full_name": "full_name",
        "Job Position:": "title",
        "deal value": TEAM,
        "Notes": None,
    }


def test_campaign_column_is_not_suggested_and_duplicates_keep_first() -> None:
    mapping = suggest_mapping(["EMAIL", "Outly Campaign", "E-mail"])
    assert mapping == {"EMAIL": "email", "E-mail": None}


def test_email_required_and_targets_validated() -> None:
    assert mapping_problems({"STATUS": "status", "X": None}) == [
        "the EMAIL column must be mapped"
    ]
    assert (
        mapping_problems({"EMAIL": "email", "SIZE": "custom:company_size", "C": TEAM})
        == []
    )
    problems = mapping_problems(
        {"EMAIL": "email", "A": "bogus", "B": "status", "C": "status"}
    )
    assert "unknown field for column 'A'" in problems
    assert "field 'status' is mapped to more than one column" in problems


def test_spreadsheet_id_from_url_or_bare_id() -> None:
    url = f"https://docs.google.com/spreadsheets/d/{SHEET}/edit#gid=0"
    assert parse_spreadsheet_id(url) == SHEET
    assert parse_spreadsheet_id(f"  {SHEET} ") == SHEET
    assert parse_spreadsheet_id("not a sheet") is None
    assert parse_spreadsheet_id("https://example.com/x") is None


def test_column_letters() -> None:
    assert [column_letter(i) for i in (0, 25, 26, 701, 702)] == [
        "A",
        "Z",
        "AA",
        "ZZ",
        "AAA",
    ]


# -- row builder -------------------------------------------------------------------


def test_row_builder_every_field_in_campaign_timezone() -> None:
    facts = LeadFacts(
        email="sarah@acme.test",
        first_sent_at=T0,
        first_name="Sarah",
        last_name="Johnson",
        title="VP Sales",
        company="Acme",
        linkedin_url="https://linkedin.com/in/s",
        country="US",
        state="TX",
        city="Austin",
        company_industry="Software",
        company_website="https://acme.test",
        company_linkedin_url="https://linkedin.com/c/acme",
        custom_fields={"company_size": 250},
        subject="Quick idea for Acme",
        opened=True,
        reply_excerpt="x" * 400,
        last_activity_at=datetime(2026, 12, 20, 23, 45, tzinfo=UTC),
    )
    row = build_row(
        facts,
        [*FIELDS, "custom:company_size", "custom:missing"],
        ZoneInfo("Asia/Kolkata"),
    )
    assert row == {
        "status": "Opened",
        "email": "sarah@acme.test",
        "full_name": "Sarah Johnson",
        "linkedin_url": "https://linkedin.com/in/s",
        "title": "VP Sales",
        "country": "US",
        "location": "Austin, TX",
        "company_industry": "Software",
        "company": "Acme",
        "company_website": "https://acme.test",
        "company_linkedin_url": "https://linkedin.com/c/acme",
        "state": "TX",
        "city": "Austin",
        "action_type": "Email Sent",
        "source": "Email Outreach",
        "first_sent_at": date(2026, 12, 19),
        "subject": "Quick idea for Acme",
        "opened": "Yes",
        "clicked": "",
        "replied": "No",
        "reply_excerpt": "x" * 300,
        "last_activity_at": date(2026, 12, 21),
        "custom:company_size": "250",
        "custom:missing": "",
    }


@pytest.mark.parametrize(
    ("flags", "status"),
    [
        ({}, "Sent"),
        ({"opened": True}, "Opened"),
        ({"opened": True, "bounced": True}, "Bounced"),
        ({"bounced": True, "unsubscribed": True}, "Unsubscribed"),
        ({"unsubscribed": True, "replied": True, "bounced": True}, "Replied"),
    ],
)
def test_status_precedence(flags: dict, status: str) -> None:
    assert field_value(lead(0, **flags), "status", UTC_TZ) == status


def test_location_and_name_skip_blanks() -> None:
    f = LeadFacts(email="a@b.test", first_sent_at=T0, first_name="Ann", state="CA")
    assert field_value(f, "location", UTC_TZ) == "CA"
    assert field_value(f, "full_name", UTC_TZ) == "Ann"


# -- differ + writer through sync_tab ----------------------------------------------------


def run(
    fake: FakeSheets,
    leads: list[LeadFacts],
    *,
    campaign=CAMPAIGN,
    name="Outbound",
    mapping=None,
    has_written=False,
    client=None,
    tz=UTC_TZ,
):
    return sync_tab(
        client or fake,
        spreadsheet_id=SHEET,
        tab_name="Leads",
        mapping=mapping or suggest_mapping(fake.tabs["Leads"][0]),
        campaign_header="OUTLY CAMPAIGN",
        has_written=has_written,
        campaign_id=campaign,
        campaign_name=name,
        tz=tz,
        leads=leads,
    )


def sample_sheet() -> FakeSheets:
    return FakeSheets(tabs={"Leads": [list(SAMPLE)], "Other": [["x"]]})


def test_new_leads_appended_with_campaign_column() -> None:
    fake = sample_sheet()
    plan = run(fake, [lead(1), lead(2)])
    rows = fake.tabs["Leads"]
    assert rows[0][-1] == "OUTLY CAMPAIGN" and len(rows) == 3
    assert (len(plan.appends), len(plan.updates)) == (2, 0)
    assert fake.cell("Leads", 2, "EMAIL") == "Lead1@Target.test"
    assert fake.cell("Leads", 2, "STATUS") == "Sent"
    assert fake.cell("Leads", 2, "OUTLY CAMPAIGN") == "Outbound [abcd1234]"
    assert fake.cell("Leads", 2, "CLICKED") == ""
    assert all(fake.cell("Leads", 2, h) == "" for h in TEAM_HEADERS)


def test_changed_outly_cells_updated_team_columns_untouched() -> None:
    fake = sample_sheet()
    run(fake, [lead(1)])
    fake.tabs["Leads"][1][SAMPLE.index("COMMENTS")] = "Call Tuesday"
    fake.tabs["Leads"][1][SAMPLE.index("QUAL STATUS")] = "Hot"
    fake.tabs["Leads"][1][SAMPLE.index("CLICKED")] = "yes (typed)"
    plan = run(
        fake,
        [lead(1, opened=True, replied=True, reply_excerpt="Sounds good")],
        has_written=True,
    )
    assert plan.appends == []
    written = {SAMPLE[c] if c < len(SAMPLE) else "?" for _, c, _ in plan.updates}
    assert written == {"STATUS", "OPENED", "REPLIED", "REPLY SUMMARY"}
    assert fake.cell("Leads", 2, "STATUS") == "Replied"
    assert fake.cell("Leads", 2, "COMMENTS") == "Call Tuesday"
    assert fake.cell("Leads", 2, "QUAL STATUS") == "Hot"
    assert fake.cell("Leads", 2, "CLICKED") == "yes (typed)"  # empty never overwrites
    assert (
        run(
            fake,
            [lead(1, opened=True, replied=True, reply_excerpt="Sounds good")],
            has_written=True,
        ).updates
        == []
    )  # converged: idempotent


def test_status_only_moves_forward_and_custom_status_kept() -> None:
    fake = sample_sheet()
    run(fake, [lead(1), lead(2)])
    status = SAMPLE.index("STATUS")
    fake.tabs["Leads"][1][status] = "Replied"
    fake.tabs["Leads"][2][status] = "Meeting booked"
    run(fake, [lead(1, opened=True), lead(2, replied=True)], has_written=True)
    assert fake.cell("Leads", 2, "STATUS") == "Replied"  # never back to Opened
    assert fake.cell("Leads", 3, "STATUS") == "Meeting booked"  # not Outly's vocabulary
    fake.tabs["Leads"][1][status] = "opened"  # case-insensitive vocabulary
    run(fake, [lead(1, bounced=True)], has_written=True)
    assert fake.cell("Leads", 2, "STATUS") == "Bounced"


def test_sorted_and_moved_rows_are_still_found() -> None:
    fake = sample_sheet()
    leads = [lead(i) for i in range(6)]
    run(fake, leads)
    header, body = fake.tabs["Leads"][0], fake.tabs["Leads"][1:]
    random.Random(7).shuffle(body)
    fake.tabs["Leads"] = [header, *body, [""] * 3, ["hand@typed.test"]]
    plan = run(fake, [lead(i, opened=(i == 4)) for i in range(6)], has_written=True)
    assert plan.appends == [] and plan.matched == 6
    row = next(
        r
        for r, line in enumerate(fake.tabs["Leads"], 1)
        if line[1] == "Lead4@Target.test"
    )
    assert fake.cell("Leads", row, "OPENED") == "Yes"
    assert sum(fake.cell("Leads", r, "OPENED") == "Yes" for r in range(2, 8)) == 1


def test_two_campaigns_in_one_tab_kept_apart() -> None:
    fake = sample_sheet()
    run(fake, [lead(1)])
    run(
        fake, [lead(1, opened=True)], campaign=OTHER, name="Second"
    )  # same email, other campaign
    rows = fake.tabs["Leads"]
    assert len(rows) == 3 and rows[0].count("OUTLY CAMPAIGN") == 1
    assert fake.cell("Leads", 2, "OPENED") == "No"
    assert fake.cell("Leads", 3, "OPENED") == "Yes"
    assert fake.cell("Leads", 3, "OUTLY CAMPAIGN") == "Second [ffff9999]"
    run(fake, [lead(1, replied=True)], has_written=True)
    assert fake.cell("Leads", 2, "STATUS") == "Replied"
    assert fake.cell("Leads", 3, "STATUS") == "Opened"


def test_rows_never_deleted_and_hand_rows_left_alone() -> None:
    fake = sample_sheet()
    run(fake, [lead(1), lead(2)])
    fake.tabs["Leads"].append(["Sent", "manual@typed.test", "Typed By Hand"])
    before = [list(r) for r in fake.tabs["Leads"]]
    plan = run(fake, [], has_written=True)  # lead data gone from Outly: nothing removed
    assert (plan.appends, plan.updates) == ([], [])
    assert fake.tabs["Leads"] == before


def test_lead_data_written_as_text_payload() -> None:
    fake = sample_sheet()
    run(
        fake,
        [
            LeadFacts(
                email="x@y.test",
                first_sent_at=T0,
                first_name='=HYPERLINK("http://e.vil","x")',
            )
        ],
    )
    assert fake.cell("Leads", 2, "FULL NAME") == '=HYPERLINK("http://e.vil","x")'


def test_tab_missing_and_header_removed() -> None:
    fake = sample_sheet()
    with pytest.raises(SheetsError) as exc:
        sync_tab(
            fake,
            spreadsheet_id=SHEET,
            tab_name="Gone",
            mapping={"EMAIL": "email"},
            campaign_header="OUTLY CAMPAIGN",
            has_written=False,
            campaign_id=CAMPAIGN,
            campaign_name="Outbound",
            tz=UTC_TZ,
            leads=[],
        )
    assert exc.value.code == "tab_missing" and not exc.value.transient
    mapping = suggest_mapping(SAMPLE)
    fake.tabs["Leads"][0][SAMPLE.index("SUBJECT LINE")] = "SUBJECT"
    with pytest.raises(NeedsMapping) as exc2:
        run(fake, [lead(1)], mapping=mapping)
    assert (
        exc2.value.code == "mapped_header_missing"
        and "SUBJECT LINE" in exc2.value.message
    )
    assert set(fake.calls) == {"titles", "get"}  # nothing written


def test_campaign_column_removed_after_writing_needs_mapping() -> None:
    fake = sample_sheet()
    with pytest.raises(NeedsMapping) as exc:
        run(fake, [lead(1)], has_written=True)
    assert exc.value.code == "campaign_column_missing"
    assert fake.tabs["Leads"] == [SAMPLE]


def test_layout_new_campaign_column_goes_after_last_header() -> None:
    layout = build_layout(
        ["EMAIL", "", "STATUS"],
        {"EMAIL": "email", "STATUS": "status"},
        "OUTLY CAMPAIGN",
    )
    assert (layout.campaign_col, layout.campaign_col_exists, layout.width) == (
        3,
        False,
        4,
    )
    plan = diff(
        layout, {}, [lead(1)], campaign_id=CAMPAIGN, campaign_name="C", tz=UTC_TZ
    )
    assert plan.appends == [["Lead1@Target.test", "", "Sent", "C [abcd1234]"]]


def test_full_32_column_tab_grows_one_column_then_writes_header() -> None:
    fake = sample_sheet()
    fake.grids["Leads"] = [1000, 32]
    run(fake, [lead(1)])
    assert fake.grids["Leads"] == [1000, 33] and fake.grids.get("Other") is None
    assert fake.calls.index("grow_columns") < fake.calls.index("update")
    assert fake.tabs["Leads"][0][32] == "OUTLY CAMPAIGN"
    assert fake.cell("Leads", 2, "OUTLY CAMPAIGN") == "Outbound [abcd1234]"


def test_grid_error_leaves_no_half_written_header() -> None:
    fake = sample_sheet()
    fake.grids["Leads"] = [1000, 32]

    class Refuses(FakeSheets):
        def grow(self, *a, **k):
            raise SheetsError("sheets_request_rejected", "nope")

    refusing = Refuses(tabs=fake.tabs, grids=fake.grids)
    with pytest.raises(SheetsError):
        run(refusing, [lead(1)])
    assert fake.tabs["Leads"] == [SAMPLE]


def test_full_1000_row_tab_grows_rows_for_new_leads() -> None:
    fake = sample_sheet()
    run(fake, [lead(i) for i in range(999)])
    assert len(fake.tabs["Leads"]) == 1000
    fake.grids["Leads"] = [1000, 33]
    run(fake, [lead(i) for i in range(1002)], has_written=True)
    assert len(fake.tabs["Leads"]) == 1003 and fake.grids["Leads"] == [1003, 33]
    assert fake.cell("Leads", 1003, "EMAIL") == "Lead1001@Target.test"


def test_existing_campaign_column_needs_no_expansion() -> None:
    fake = sample_sheet()
    run(fake, [lead(1)])
    fake.calls.clear()
    run(fake, [lead(1), lead(2)], has_written=True)
    assert "grow_columns" not in fake.calls and fake.grids["Leads"][1] == 33
    assert len(fake.tabs["Leads"]) == 3


# -- REST client (httpx.MockTransport) -------------------------------------------------------


@pytest.fixture(scope="module")
def key_info() -> dict:
    pem = (
        rsa.generate_private_key(public_exponent=65537, key_size=2048)
        .private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        .decode()
    )
    return {
        "type": "service_account",
        "project_id": "p",
        "private_key_id": "k1",
        "private_key": pem,
        "client_email": "outly-sheets@p.iam.gserviceaccount.com",
        "client_id": "1",
        "token_uri": "https://oauth2.googleapis.com/token",
    }


def settings_with(value: str) -> Settings:
    s = Settings.current().model_copy()
    s.google_sheets_service_account_json = SecretStr(value)
    return s


def test_service_account_config(
    key_info: dict, caplog: pytest.LogCaptureFixture
) -> None:
    assert load_service_account(settings_with("")) is None
    with caplog.at_level(logging.WARNING):
        assert load_service_account(settings_with("not base64!")) is None
        broken = dict(
            key_info,
            private_key="-----BEGIN PRIVATE KEY-----\nZm9v\n-----END PRIVATE KEY-----\n",
        )
        assert (
            load_service_account(
                settings_with(base64.b64encode(json.dumps(broken).encode()).decode())
            )
            is None
        )
    assert "PRIVATE KEY" not in caplog.text and "Zm9v" not in caplog.text
    account = load_service_account(
        settings_with(base64.b64encode(json.dumps(key_info).encode()).decode())
    )
    assert (
        account is not None
        and account.client_email == "outly-sheets@p.iam.gserviceaccount.com"
    )
    assert "PRIVATE" not in repr(account)


class Recorder:
    def __init__(self, responses: list[httpx.Response]) -> None:
        self.responses = responses
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        self.requests.append(request)
        return self.responses.pop(0)


def client_for(key_info: dict, responses: list[httpx.Response]):
    from app.modules.sheets_sync.google_client import ServiceAccount

    recorder, sleeps = Recorder(responses), []
    client = HttpSheetsClient(
        ServiceAccount(key_info["client_email"], key_info),
        http=httpx.Client(transport=httpx.MockTransport(recorder)),
        sleep=sleeps.append,
    )
    return client, recorder, sleeps


def test_writes_use_raw_input_and_bearer_token(key_info: dict) -> None:
    client, rec, _ = client_for(key_info, [httpx.Response(200, json={})])
    formula = '=HYPERLINK("http://e.vil","click")'
    client.update_ranges(SHEET, [("'Leads'!C2", [[formula]])])
    (update,) = rec.requests
    assert json.loads(update.content) == {
        "valueInputOption": "RAW",
        "data": [{"range": "'Leads'!C2", "values": [[formula]]}],
    }
    assert update.headers["Authorization"] == "Bearer tok"


def test_429_and_5xx_back_off_then_succeed(key_info: dict) -> None:
    ok = httpx.Response(200, json={"sheets": [{"properties": {"title": "Leads"}}]})
    client, rec, sleeps = client_for(
        key_info, [httpx.Response(429), httpx.Response(503), ok]
    )
    assert client.sheet_titles(SHEET) == ["Leads"]
    assert sleeps == [1.0, 2.0] and len(rec.requests) == 3


def test_quota_exhausted_is_transient(key_info: dict) -> None:
    client, rec, sleeps = client_for(key_info, [httpx.Response(429)] * 4)
    with pytest.raises(SheetsError) as exc:
        client.sheet_titles(SHEET)
    assert exc.value.code == "sheets_unavailable" and exc.value.transient
    assert sleeps == [1.0, 2.0, 4.0] and len(rec.requests) == 4


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (403, "sheet_not_shared"),
        (404, "sheet_not_found"),
        (400, "sheets_request_rejected"),
    ],
)
def test_permanent_errors_not_retried(key_info: dict, status: int, code: str) -> None:
    client, rec, sleeps = client_for(
        key_info, [httpx.Response(status, json={"error": {"message": "nope"}})]
    )
    with pytest.raises(SheetsError) as exc:
        client.get_ranges(SHEET, ["'Leads'!1:1"], columns=False)
    assert exc.value.code == code and not exc.value.transient
    assert sleeps == [] and len(rec.requests) == 1
    if status == 403:
        assert "outly-sheets@p.iam.gserviceaccount.com" in exc.value.message


def test_batch_get_columns(key_info: dict) -> None:
    body = {"valueRanges": [{"values": [["a@b.test", "", "c@d.test"]]}, {}]}
    client, rec, _ = client_for(key_info, [httpx.Response(200, json=body)])
    out = client.get_ranges(SHEET, ["'Leads'!B2:B", "'Leads'!C2:C"], columns=True)
    assert out == [[["a@b.test", "", "c@d.test"]], []]
    assert rec.requests[0].url.params["majorDimension"] == "COLUMNS"
    assert rec.requests[0].url.params.get_list("ranges") == [
        "'Leads'!B2:B",
        "'Leads'!C2:C",
    ]


def test_grid_and_grow_requests(key_info: dict) -> None:
    props = {
        "sheets": [
            {"properties": {"sheetId": 0, "title": "Other"}},
            {
                "properties": {
                    "sheetId": 7,
                    "title": "Leads",
                    "gridProperties": {"rowCount": 1000, "columnCount": 32},
                }
            },
        ]
    }
    client, rec, _ = client_for(
        key_info, [httpx.Response(200, json=props), httpx.Response(200, json={})]
    )
    assert client.grid(SHEET, "Leads") == (7, 1000, 32)
    client.grow(SHEET, 7, "COLUMNS", 32, 1)
    get, grow = rec.requests
    assert get.url.params["fields"] == (
        "sheets(properties(sheetId,title,gridProperties))"
    )
    assert grow.url.path.endswith(f"{SHEET}:batchUpdate")
    assert json.loads(grow.content) == {
        "requests": [
            {
                "insertDimension": {
                    "range": {
                        "sheetId": 7,
                        "dimension": "COLUMNS",
                        "startIndex": 32,
                        "endIndex": 33,
                    },
                    "inheritFromBefore": True,
                }
            }
        ]
    }


# -- real dates, and formatting never changed: the real client over FakeSheets.handle ----


def rest(key_info: dict, fake: FakeSheets) -> HttpSheetsClient:
    from app.modules.sheets_sync.google_client import ServiceAccount

    return HttpSheetsClient(
        ServiceAccount(key_info["client_email"], key_info),
        http=httpx.Client(transport=httpx.MockTransport(fake.handle)),
        sleep=lambda _s: None,
    )


def paint(fake: FakeSheets, rows: int, cols: int) -> None:
    """Pre-format rows 2..`rows` of Leads, a distinct style per row and column."""
    for r in range(1, rows):
        for c in range(cols):
            fake.styles[("Leads", r, c)] = f"r{r}c{c}"


def operations(fake: FakeSheets) -> list[dict]:
    """Every spreadsheets.batchUpdate operation sent."""
    return [
        op
        for _, path, body in fake.requests
        if path.endswith(":batchUpdate") and "/values:" not in path
        for op in body["requests"]
    ]


def test_date_serial() -> None:
    assert date_serial(date(1899, 12, 31)) == 1
    assert date_serial(date(2026, 12, 17)) == 46373


def test_dates_are_real_values_in_campaign_timezone(key_info: dict) -> None:
    fake = sample_sheet()
    late = LeadFacts(
        email="a@b.test",
        first_sent_at=datetime(2026, 12, 16, 20, 0, tzinfo=UTC),  # 01:30 on 17 Dec IST
        last_activity_at=datetime(2026, 12, 17, 18, 29, tzinfo=UTC),  # 23:59 IST
    )
    kolkata = ZoneInfo("Asia/Kolkata")
    run(fake, [late], client=rest(key_info, fake), tz=kolkata)
    for header in ("EMAIL SENT DATE", "LAST ACTIVITY DATE"):
        assert fake.tabs["Leads"][1][SAMPLE.index(header)] == 46373
        assert fake.cell("Leads", 2, header) == "17-Dec-2026"
    assert operations(fake)[-1] == {
        "updateCells": {
            "start": {
                "sheetId": 0,
                "rowIndex": 1,
                "columnIndex": SAMPLE.index("LAST ACTIVITY DATE"),
            },
            "rows": [
                {
                    "values": [
                        {
                            "userEnteredValue": {"numberValue": 46373},
                            "userEnteredFormat": {
                                "numberFormat": {
                                    "type": "DATE",
                                    "pattern": "dd-mmm-yyyy",
                                }
                            },
                        }
                    ]
                }
            ],
            "fields": "userEnteredValue,userEnteredFormat.numberFormat",
        }
    }
    again = run(fake, [late], client=rest(key_info, fake), tz=kolkata, has_written=True)
    assert (again.updates, again.appends) == ([], [])  # converged


def test_old_text_dates_become_real_dates(key_info: dict) -> None:
    fake = sample_sheet()
    run(fake, [lead(1)])
    col = SAMPLE.index("EMAIL SENT DATE")
    fake.tabs["Leads"][1][col] = "2026-12-19 10:00"
    plan = run(fake, [lead(1)], client=rest(key_info, fake), has_written=True)
    assert plan.updates == [(2, col, date(2026, 12, 19))]
    assert fake.tabs["Leads"][1][col] == date_serial(date(2026, 12, 19))


def test_date_like_custom_field_stays_text() -> None:
    fake = FakeSheets(tabs={"Leads": [["EMAIL", "RENEWAL"]]})
    run(
        fake,
        [lead(1, custom_fields={"renewal": "2026-12-17"})],
        mapping={"EMAIL": "email", "RENEWAL": "custom:renewal"},
    )
    assert fake.tabs["Leads"][1][1] == "2026-12-17" and "dates" not in fake.calls


def test_new_rows_fill_preformatted_rows_and_change_no_formatting(
    key_info: dict,
) -> None:
    fake = sample_sheet()
    fake.grids["Leads"] = [50, 40]
    paint(fake, 50, 40)
    team = SAMPLE.index("QUAL STATUS")
    fake.tabs["Leads"] += [["Sent", "hand@typed.test"], [], ["", "last@typed.test"]]
    fake.tabs["Leads"].append([""] * team + ["Cold"])  # a prefilled team default
    styles = dict(fake.styles)
    client = rest(key_info, fake)
    plan = run(fake, [lead(1), lead(2)], client=client)
    assert plan.append_rows == [5, 6]  # below the last EMAIL, not in the row 3 gap
    assert fake.cell("Leads", 5, "EMAIL") == "Lead1@Target.test"
    assert fake.cell("Leads", 6, "EMAIL") == "Lead2@Target.test"
    assert fake.cell("Leads", 5, "QUAL STATUS") == "Cold"
    run(fake, [lead(1, replied=True), lead(3)], client=client, has_written=True)
    assert fake.cell("Leads", 7, "EMAIL") == "Lead3@Target.test"

    assert fake.styles == styles and fake.grids["Leads"] == [50, 40]
    date_cols = {SAMPLE.index("EMAIL SENT DATE"), SAMPLE.index("LAST ACTIVITY DATE")}
    assert operations(fake)
    for op in operations(fake):  # the only formatting ever sent is a date's format
        cells = op["updateCells"]
        assert cells["fields"] == "userEnteredValue,userEnteredFormat.numberFormat"
        assert cells["start"]["sheetId"] == 0
        assert cells["start"]["columnIndex"] in date_cols
        (value,) = cells["rows"][0]["values"]
        assert set(value) == {"userEnteredValue", "userEnteredFormat"}
        assert set(value["userEnteredFormat"]) == {"numberFormat"}
    assert not any(":append" in path for _, path, _ in fake.requests)
    assert "INSERT_ROWS" not in json.dumps(fake.requests)
    assert fake.tabs["Other"] == [["x"]]


def test_rows_with_other_content_below_the_data_are_not_overwritten() -> None:
    fake = sample_sheet()
    checkbox = [""] * len(SAMPLE)
    checkbox[SAMPLE.index("OPENED")] = "FALSE"  # unticked: still an empty row
    fake.tabs["Leads"] += [["Sent", "hand@typed.test"], ["TOTAL"], checkbox]
    plan = run(fake, [lead(1)])
    assert plan.append_rows == [4] and fake.tabs["Leads"][2] == ["TOTAL"]
    assert fake.cell("Leads", 4, "OPENED") == "No"


def test_full_grid_grows_at_the_end_with_inherited_formatting(key_info: dict) -> None:
    fake = sample_sheet()
    fake.tabs["Leads"] += [["Sent", "a@b.test"], ["Sent", "c@d.test"]]
    fake.grids["Leads"] = [3, 32]
    paint(fake, 3, 32)
    before = dict(fake.styles)
    run(fake, [lead(1), lead(2)], client=rest(key_info, fake))
    inserts = [o["insertDimension"] for o in operations(fake) if "insertDimension" in o]
    assert inserts == [
        {
            "range": {
                "sheetId": 0,
                "dimension": dimension,
                "startIndex": start,
                "endIndex": end,
            },
            "inheritFromBefore": True,
        }
        for dimension, start, end in (("COLUMNS", 32, 33), ("ROWS", 3, 5))
    ]
    assert fake.grids["Leads"] == [5, 33]
    assert before.items() <= fake.styles.items()
    assert fake.styles[("Leads", 4, 0)] == "r2c0"  # like the row above
    assert fake.styles[("Leads", 1, 32)] == "r1c31"  # like the column to its left
    assert fake.cell("Leads", 5, "OUTLY CAMPAIGN") == "Outbound [abcd1234]"
