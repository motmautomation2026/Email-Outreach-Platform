"""CC/BCC rules (ADR-0027 D2-D4, D6): validation on save, resolution against a
lead's frozen variables, send-time filtering and the content digest."""

from __future__ import annotations

import pytest

from app.core.errors import AppError
from app.modules.campaigns.cc_recipients import (
    MAX_PER_FIELD,
    effective_cc_bcc,
    filter_recipients,
    resolve_entries,
    validate_cc_bcc,
    validate_typed_addresses,
)
from app.modules.campaigns.message_rendering import compute_content_digest

LEAD = {
    "email": "ana@target.test",
    "first_name": "Ana",
    "custom_fields": {
        "assistant": "Pat@Target.test",
        "blank": "  ",
        "bad": "Pat <pat@target.test>",
    },
}


# --- validation on save --------------------------------------------------------


def test_accepts_addresses_and_single_variables() -> None:
    cc, bcc = validate_cc_bcc(
        [" Boss@Acme.test ", "{{custom.assistant}}"], ["{{ email }}"]
    )
    assert cc == ["Boss@Acme.test", "{{custom.assistant}}"]
    assert bcc == ["{{ email }}"]


@pytest.mark.parametrize(
    "entry",
    [
        "not-an-address",
        "a@b.test, c@d.test",
        "Name <a@b.test>",
        "a@b.test\r\nBcc: evil@x.test",
        "a@b.test\nX: y",
        # composed: an address must never be built from lead data
        "{{first_name}}@acme.test",
        "{{custom.x}}{{custom.y}}",
        "{{first_name | someone@x.test}}",  # no fallbacks
        "{{unknown_field}}",
        "{{__class__}}",
        "{{}}",
    ],
)
def test_refuses_invalid_entries(entry: str) -> None:
    with pytest.raises(AppError) as exc:
        validate_cc_bcc([entry], [])
    assert exc.value.status_code == 422


def test_refuses_more_than_five_duplicates_and_overlap() -> None:
    six = [f"p{i}@x.test" for i in range(MAX_PER_FIELD + 1)]
    with pytest.raises(AppError):
        validate_cc_bcc(six, [])
    with pytest.raises(AppError):
        validate_cc_bcc([], six)
    with pytest.raises(AppError, match="more than once"):
        validate_cc_bcc(["a@x.test", "A@X.test"], [])
    with pytest.raises(AppError, match="both CC and BCC"):
        validate_cc_bcc(["a@x.test"], ["a@x.test"])


def test_refuses_the_sender_mailbox() -> None:
    with pytest.raises(AppError, match="sending mailbox"):
        validate_cc_bcc(["Sender@Acme.test"], [], sender_addresses=["sender@acme.test"])


def test_typed_test_addresses_refuse_variables() -> None:
    assert validate_typed_addresses(["me@acme.test"], [" bcc@acme.test"]) == (
        ["me@acme.test"],
        ["bcc@acme.test"],
    )
    with pytest.raises(AppError, match="variable"):
        validate_typed_addresses(["{{email}}"], [])


# --- effective configuration (D1, D6) ---------------------------------------------


def test_effective_configuration_by_mode() -> None:
    camp = (["c@x.test"], ["b@x.test"])
    step = (["s@x.test"], [])
    assert effective_cc_bcc(*camp, "INHERIT", *step) == (["c@x.test"], ["b@x.test"])
    assert effective_cc_bcc(*camp, "REPLACE", *step) == (["s@x.test"], [])
    assert effective_cc_bcc(*camp, "NONE", *step) == ([], [])


def test_threaded_inherit_keeps_the_parents_cc_and_resolves_bcc_fresh() -> None:
    cc, bcc = effective_cc_bcc(
        ["c@x.test"],
        ["crm@x.test"],
        "INHERIT",
        [],
        [],
        parent_cc=["what-the-thread-saw@x.test"],
    )
    assert cc == ["what-the-thread-saw@x.test"]
    assert bcc == ["crm@x.test"]
    # An explicit step choice wins over the parent.
    assert effective_cc_bcc([], [], "NONE", [], [], parent_cc=["p@x.test"]) == ([], [])


# --- resolution (D3) --------------------------------------------------------------


def test_resolves_variables_and_drops_empty_or_invalid_values() -> None:
    addresses, dropped = resolve_entries(
        [
            "{{custom.assistant}}",
            "{{custom.blank}}",
            "{{custom.bad}}",
            "{{custom.missing}}",
            "x@y.test",
        ],
        LEAD,
    )
    assert addresses == ["Pat@Target.test", "x@y.test"]
    assert [d.reason for d in dropped] == ["empty", "invalid", "empty"]


def test_a_variable_value_with_a_newline_is_dropped_not_injected() -> None:
    addresses, dropped = resolve_entries(
        ["{{custom.evil}}"], {"custom_fields": {"evil": "a@b.test\r\nBcc: x@y.test"}}
    )
    assert addresses == [] and dropped[0].reason == "invalid"


# --- filtering (D4) ---------------------------------------------------------------


def test_filters_to_sender_duplicates_and_blocked_addresses() -> None:
    result = filter_recipients(
        [
            "ana@target.test",
            "Boss@acme.test",
            "boss@ACME.test",
            "sender@acme.test",
            "gone@x.test",
        ],
        ["boss@acme.test", "other-lead@x.test", "crm@acme.test"],
        to_address="Ana@Target.test",
        sender_address="sender@acme.test",
        blocked={"gone@x.test": "suppressed", "other-lead@x.test": "other_lead"},
    )
    assert result.cc == ("Boss@acme.test",)
    assert result.bcc == ("crm@acme.test",)
    assert sorted((d.field, d.reason) for d in result.dropped) == [
        ("bcc", "duplicate"),
        ("bcc", "other_lead"),
        ("cc", "duplicate"),
        ("cc", "is_recipient"),
        ("cc", "is_sender"),
        ("cc", "suppressed"),
    ]
    assert result.recipient_count == 3


def test_bcc_can_be_refused_for_a_provider() -> None:
    result = filter_recipients(
        [],
        ["crm@acme.test"],
        to_address="a@x.test",
        sender_address="s@x.test",
        blocked={},
        refuse_bcc=True,
    )
    assert result.bcc == () and result.dropped[0].reason == "provider_bcc_refused"


def test_filtering_nothing_is_a_single_recipient() -> None:
    result = filter_recipients(
        [], [], to_address="a@x.test", sender_address="s@x.test", blocked={}
    )
    assert (result.cc, result.bcc, result.dropped, result.recipient_count) == (
        (),
        (),
        (),
        1,
    )


# --- digest (D3, D14) ---------------------------------------------------------------


def test_digest_is_unchanged_without_cc_and_covers_cc_when_present() -> None:
    plain = compute_content_digest("S", "<p>B</p>", 1)
    assert compute_content_digest("S", "<p>B</p>", 1, cc=(), bcc=()) == plain
    with_cc = compute_content_digest("S", "<p>B</p>", 1, cc=("a@x.test",), bcc=())
    with_bcc = compute_content_digest("S", "<p>B</p>", 1, cc=(), bcc=("a@x.test",))
    assert len({plain, with_cc, with_bcc}) == 3


def test_digests_change_only_for_a_step_with_its_own_copies() -> None:
    from app.modules.campaigns.message_rendering import compute_sequence_content_digest
    from app.modules.personalization.config_schema import compute_approval_digest

    base = [
        {
            "position": 1,
            "kind": "EMAIL",
            "email_subject": "s",
            "email_body_html": "b",
            "wait_duration_minutes": None,
        }
    ]
    inherit = [{**base[0], "email_cc_mode": "INHERIT", "email_cc": [], "email_bcc": []}]
    replace = [
        {
            **base[0],
            "email_cc_mode": "REPLACE",
            "email_cc": ["a@x.test"],
            "email_bcc": [],
        }
    ]
    seq = compute_sequence_content_digest
    assert seq(base) == seq(inherit) != seq(replace)

    def approval(steps):
        return compute_approval_digest(config=None, steps=steps, model="m")

    assert approval(base) == approval(inherit) != approval(replace)


def test_max_recipients_per_email() -> None:
    from app.modules.campaigns.cc_recipients import max_recipients_per_email

    steps = [
        {"kind": "EMAIL", "email_cc_mode": "INHERIT"},
        {"kind": "WAIT"},
        {
            "kind": "EMAIL",
            "email_cc_mode": "REPLACE",
            "email_cc": ["a", "b", "c"],
            "email_bcc": ["d"],
        },
        {"kind": "EMAIL", "email_cc_mode": "NONE"},
    ]
    assert max_recipients_per_email(["x"], ["y"], steps) == 5
    assert max_recipients_per_email([], [], [{"kind": "EMAIL"}]) == 1
