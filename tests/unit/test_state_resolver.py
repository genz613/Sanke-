"""Resolver precedence, tested on hand-written snapshots — no browser needed.

The probe's real-DOM behaviour is covered by the opt-in Firefox fixtures; here
the snapshot contract is the input, so these stay fast and deterministic.
"""

import pytest

from mail_engine.locators.state_registry import NEGATIVE_SUFFIX
from mail_engine.locators.state_resolver import (
    AMBIGUOUS,
    RESOLVED,
    UNKNOWN,
    explain,
    resolve,
)

RULES = {
    "OTP_CODE": {
        "rank": 10,
        "url_host": ["login.live.com"],
        "any_text": ["enter the code"],
        "none_text": ["privacy statement"],
        "require_locator": "IDENTITY_VERIFICATION",
        "absent_locator": ["USE_PASSWORD", "PASSWORD_FIELD"],
    },
    "PASSWORD_ENTRY": {
        "rank": 20,
        "url_host": ["login.live.com"],
        "any_text": ["password"],
        "require_locator": "PASSWORD_FIELD",
    },
    "DAILY_LIMIT": {"rank": 5, "any_text": ["daily limit"]},
}


def snap(**overrides):
    base = {
        "url": "https://login.live.com/x",
        "host": "login.live.com",
        "scope": {"kind": "main", "active": False},
        "text": "", "text_len": 0,
        "hits": {}, "visible": {}, "fingerprint": "abc123",
    }
    base.update(overrides)
    return base


# ----------------------------------------------------------------- precedence
def test_active_dialog_beats_a_background_page_with_more_phrases():
    """Phrase count must not outrank the surface the user is acting on."""
    rules = {
        "OTP_CODE": {"rank": 10, "any_text": ["enter the code"]},
        "PASSWORD_ENTRY": {"rank": 20, "any_text": ["password", "forgot password"]},
    }
    result = resolve(snap(
        scope={"kind": "dialog", "active": True},
        hits={"OTP_CODE": ["enter the code"],
              "PASSWORD_ENTRY": ["password", "forgot password"]},
    ), rules)

    assert result.status == RESOLVED
    assert result.state == "OTP_CODE"          # 1 phrase beats 2
    assert "active-dialog" in result.reason


def test_structural_confirmation_outranks_text_alone():
    rules = {
        "PASSWORD_ENTRY": {"rank": 20, "any_text": ["password"],
                           "require_locator": "PASSWORD_FIELD"},
        "DAILY_LIMIT": {"rank": 20, "any_text": ["password"]},
    }
    result = resolve(snap(
        hits={"PASSWORD_ENTRY": ["password"], "DAILY_LIMIT": ["password"]},
        visible={"PASSWORD_FIELD": True},
    ), rules)

    assert result.state == "PASSWORD_ENTRY"
    assert "structural-confirmation" in result.reason


def test_rank_breaks_a_tie_before_phrase_count_does():
    rules = {
        "FIRST": {"rank": 10, "any_text": ["shared"]},
        "SECOND": {"rank": 20, "any_text": ["shared", "extra"]},
    }
    result = resolve(snap(hits={"FIRST": ["shared"], "SECOND": ["shared", "extra"]}), rules)

    assert result.state == "FIRST"


def test_phrase_count_only_decides_when_everything_else_ties():
    rules = {
        "FIRST": {"rank": 10, "any_text": ["a"]},
        "SECOND": {"rank": 10, "any_text": ["a", "b"]},
    }
    result = resolve(snap(hits={"FIRST": ["a"], "SECOND": ["a", "b"]}), rules)

    assert result.state == "SECOND"


# ---------------------------------------------------------------- hard filters
def test_negative_text_vetoes_a_state_outright():
    result = resolve(snap(
        scope={"kind": "dialog", "active": True},
        hits={"OTP_CODE": ["enter the code"],
              "OTP_CODE" + NEGATIVE_SUFFIX: ["privacy statement"]},
        visible={"IDENTITY_VERIFICATION": True},
    ), RULES)

    assert result.status == UNKNOWN
    assert "vetoed by none_text" in result.rejected["OTP_CODE"]


def test_escape_hatch_blocks_a_terminal_state():
    """The Step 2 lesson as data: a way out means the flow is not stuck."""
    result = resolve(snap(
        scope={"kind": "dialog", "active": True},
        hits={"OTP_CODE": ["enter the code"]},
        visible={"IDENTITY_VERIFICATION": True, "USE_PASSWORD": True},
    ), RULES)

    assert result.state != "OTP_CODE"
    assert "escape hatch USE_PASSWORD still available" in result.rejected["OTP_CODE"]


def test_host_constraint_filters_before_scoring():
    result = resolve(snap(
        host="www.microsoft.com",
        hits={"OTP_CODE": ["enter the code"]},
        visible={"IDENTITY_VERIFICATION": True},
    ), RULES)

    assert result.status == UNKNOWN
    assert "not in ['login.live.com']" in result.rejected["OTP_CODE"]


# ------------------------------------------------- three-way visibility values
def test_required_locator_evaluated_absent_disqualifies():
    result = resolve(snap(
        hits={"PASSWORD_ENTRY": ["password"]},
        visible={"PASSWORD_FIELD": False},          # evaluated, not there
    ), RULES)

    assert result.status == UNKNOWN
    assert "evaluated absent" in result.rejected["PASSWORD_ENTRY"]


def test_unevaluable_locator_is_not_treated_as_absent():
    """Key omitted means the probe could not check it, not that it is missing."""
    result = resolve(snap(
        hits={"PASSWORD_ENTRY": ["password"]},
        visible={},                                  # nothing evaluated
    ), RULES)

    assert result.status == RESOLVED
    assert result.state == "PASSWORD_ENTRY"
    assert "structural-confirmation" not in result.reason   # matched on text only


# ------------------------------------------------------------ non-resolutions
def test_nothing_matching_is_unknown_not_a_status():
    result = resolve(snap(), RULES)

    assert result.status == UNKNOWN
    assert result.state is None
    assert result.candidates == ()


def test_a_true_tie_is_ambiguous_rather_than_an_arbitrary_pick():
    rules = {
        "FIRST": {"rank": 10, "any_text": ["shared"]},
        "SECOND": {"rank": 10, "any_text": ["shared"]},
    }
    result = resolve(snap(hits={"FIRST": ["shared"], "SECOND": ["shared"]}), rules)

    assert result.status == AMBIGUOUS
    assert result.candidates == ("FIRST", "SECOND")
    assert result.state is None


@pytest.mark.parametrize("snapshot", [None, {}, {"hits": None}, {"scope": None}])
def test_odd_snapshots_resolve_to_unknown_instead_of_raising(snapshot):
    assert resolve(snapshot, RULES).status == UNKNOWN


def test_empty_rule_table_is_unknown():
    assert resolve(snap(hits={"OTP_CODE": ["enter the code"]}), {}).status == UNKNOWN


# ------------------------------------------------------------------ reporting
def test_resolution_carries_inspectable_evidence_not_a_confidence_number():
    result = resolve(snap(
        scope={"kind": "dialog", "active": True},
        hits={"OTP_CODE": ["enter the code"]},
        visible={"IDENTITY_VERIFICATION": True},
    ), RULES)

    assert result.evidence == {
        "scope": "dialog",
        "phrases": ["enter the code"],
        "selectors": ["IDENTITY_VERIFICATION"],
        "host_match": True,
        "fingerprint": "abc123",
    }
    assert "confidence" not in result.reason
    assert result.reason == (
        "active-dialog + structural-confirmation + host-pinned + phrase-match + no-negative-guard"
    )


def test_explain_names_the_winner_and_why_the_others_lost():
    result = resolve(snap(
        scope={"kind": "dialog", "active": True},
        hits={"OTP_CODE": ["enter the code"], "PASSWORD_ENTRY": ["password"]},
        visible={"IDENTITY_VERIFICATION": True, "PASSWORD_FIELD": False},
    ), RULES)

    text = explain(result)
    assert text.startswith("OTP_CODE selected")
    assert "rejected:" in text
    assert "PASSWORD_ENTRY - required locator PASSWORD_FIELD evaluated absent" in text
