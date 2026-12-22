"""Escalation stops at typed exceptions — RecoveryManager owns the row."""

import pytest

from mail_engine.locators import StateRegistry
from mail_engine.locators.escalation import escalate
from mail_engine.locators.progress_guard import (
    CYCLE,
    PROGRESSING,
    STABLE_UNKNOWN,
    STUCK,
    ProgressDecision,
)
from mail_engine.locators.state_resolver import AMBIGUOUS, RESOLVED, UNKNOWN, Resolution
from mail_engine.locators.transition_trace import TransitionTrace
from mail_engine.recovery import RecoveryManager
from mail_engine.recovery.exceptions import (
    AccountBlockedError,
    DailyLimitReachedError,
    LoginFailedError,
    NeedsVerificationError,
)

RULES = StateRegistry().rules()


def resolved(state):
    return Resolution(status=RESOLVED, state=state, evidence={"fingerprint": "fp"})


def moving(status=PROGRESSING, detail=""):
    return ProgressDecision(status=status, detail=detail)


# ------------------------------------------------------- terminal conditions
@pytest.mark.parametrize("state,error_type", [
    ("ACCOUNT_BLOCKED", AccountBlockedError),
    ("DAILY_LIMIT", DailyLimitReachedError),
    ("OTP_CODE", NeedsVerificationError),
    ("HUMAN_CHALLENGE", NeedsVerificationError),
])
def test_terminal_states_map_to_their_typed_exception(state, error_type):
    error = escalate(resolved(state), moving(), RULES)

    assert isinstance(error, error_type)


@pytest.mark.parametrize("state,kind", [("OTP_CODE", "otp"), ("HUMAN_CHALLENGE", "human")])
def test_verification_carries_which_challenge_appeared(state, kind):
    error = escalate(resolved(state), moving(), RULES)

    assert error.kind == kind


def test_navigable_states_escalate_nothing():
    for state in ("EMAIL_ENTRY", "PASSWORD_CHOICE", "PASSWORD_ENTRY", "MAILBOX"):
        assert escalate(resolved(state), moving(), RULES) is None


# -------------------------------------------------------- movement failures
@pytest.mark.parametrize("status", [STUCK, CYCLE, STABLE_UNKNOWN])
def test_movement_failures_are_generic_login_failures(status):
    error = escalate(resolved("PASSWORD_ENTRY"), moving(status, "detail here"), RULES)

    assert isinstance(error, LoginFailedError)
    assert "PASSWORD_ENTRY" in error.detail


def test_stable_unknown_without_a_state_still_escalates():
    error = escalate(Resolution(status=UNKNOWN), moving(STABLE_UNKNOWN), RULES)

    assert isinstance(error, LoginFailedError)
    assert "UNKNOWN" in error.detail


@pytest.mark.parametrize("status", [UNKNOWN, AMBIGUOUS])
def test_one_unreadable_snapshot_is_not_a_failure(status):
    """Ignorance is a reason to look again, not to fail the account."""
    assert escalate(Resolution(status=status), None, RULES) is None
    assert escalate(Resolution(status=status), moving(PROGRESSING), RULES) is None


# ------------------------------------------------------------------ ordering
def test_a_terminal_condition_outranks_being_stuck_on_it():
    """Stuck on the blocked screen is still a blocked account, not a retry."""
    error = escalate(resolved("ACCOUNT_BLOCKED"), moving(STUCK), RULES)

    assert isinstance(error, AccountBlockedError)
    assert not isinstance(error, LoginFailedError)


# ------------------------------------------------------------------- policy
def test_recovery_manager_remains_the_only_thing_that_names_a_status():
    """The seam: escalation emits exceptions, RecoveryManager emits statuses."""
    manager = RecoveryManager()

    assert manager.resolve(escalate(resolved("ACCOUNT_BLOCKED"), moving(), RULES)) \
        .mark_status == "BLOCKED"
    assert manager.resolve(escalate(resolved("OTP_CODE"), moving(), RULES)) \
        .mark_status == "NEED_VERIFICATION"
    assert manager.resolve(escalate(resolved("PASSWORD_ENTRY"), moving(STUCK), RULES)) \
        .mark_status == "NOT_LOGINED"


def test_escalation_never_names_a_sender_status():
    import mail_engine.locators.escalation as module

    source = open(module.__file__, encoding="utf-8").read()
    body = source.split('"""', 2)[-1]          # skip the module docstring
    for status in ("NOT_LOGINED", "PENDING", "USED"):
        assert status not in body


# -------------------------------------------------------------------- trace
def test_detail_carries_the_path_when_a_trace_is_supplied():
    trace = TransitionTrace(clock=lambda: 0.0)
    trace.record(resolved("EMAIL_ENTRY"))
    trace.record(resolved("PASSWORD_CHOICE"))
    trace.record(resolved("OTP_CODE"))

    error = escalate(resolved("OTP_CODE"), moving(), RULES, trace)

    assert "EMAIL_ENTRY -> PASSWORD_CHOICE -> OTP_CODE" in error.detail


def test_an_empty_trace_adds_nothing():
    error = escalate(resolved("OTP_CODE"), moving(), RULES, TransitionTrace(clock=lambda: 0.0))

    assert error.detail == "OTP_CODE"
