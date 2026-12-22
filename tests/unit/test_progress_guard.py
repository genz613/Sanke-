"""ProgressGuard: movement, stalls and loops — state and fingerprint together."""

import pytest

from mail_engine.locators.progress_guard import (
    CYCLE,
    PROGRESSING,
    STABLE_UNKNOWN,
    STUCK,
    ProgressGuard,
)
from mail_engine.locators.state_resolver import AMBIGUOUS, RESOLVED, UNKNOWN, Resolution


def resolved(state, fingerprint):
    return Resolution(status=RESOLVED, state=state, evidence={"fingerprint": fingerprint})


def unresolved(status=UNKNOWN, fingerprint=""):
    return Resolution(status=status, evidence={"fingerprint": fingerprint})


def test_same_state_with_changing_content_is_still_progressing():
    """A screen can stay one logical state while its content settles."""
    guard = ProgressGuard(limit=3)

    for fingerprint in ("a", "b", "c", "d"):
        decision = guard.record(resolved("PASSWORD_ENTRY", fingerprint))

    assert decision.status == PROGRESSING
    assert decision.state == "PASSWORD_ENTRY"


def test_same_state_and_same_fingerprint_is_stuck():
    guard = ProgressGuard(limit=3)

    guard.record(resolved("PASSWORD_ENTRY", "a"))
    guard.record(resolved("PASSWORD_ENTRY", "a"))
    decision = guard.record(resolved("PASSWORD_ENTRY", "a"))

    assert decision.status == STUCK
    assert "unchanged for 3 observations" in decision.detail


def test_stuck_needs_the_full_limit_not_two_observations():
    guard = ProgressGuard(limit=3)

    guard.record(resolved("PASSWORD_ENTRY", "a"))
    decision = guard.record(resolved("PASSWORD_ENTRY", "a"))

    assert decision.status == PROGRESSING


def test_revisited_state_with_repeating_fingerprints_is_a_cycle():
    guard = ProgressGuard(limit=3)

    for _ in range(3):
        guard.record(resolved("PASSWORD_CHOICE", "a"))
        decision = guard.record(resolved("PASSWORD_ENTRY", "b"))

    assert decision.status == CYCLE
    assert "revisited" in decision.detail


def test_alternating_states_with_fresh_content_are_not_a_cycle():
    guard = ProgressGuard(limit=3)

    decisions = []
    for index in range(3):
        decisions.append(guard.record(resolved("PASSWORD_CHOICE", f"a{index}")))
        decisions.append(guard.record(resolved("PASSWORD_ENTRY", f"b{index}")))

    assert all(decision.status == PROGRESSING for decision in decisions)


@pytest.mark.parametrize("status", [UNKNOWN, AMBIGUOUS])
def test_unresolved_with_changing_content_keeps_observing(status):
    guard = ProgressGuard(limit=3)

    for fingerprint in ("a", "b", "c", "d"):
        decision = guard.record(unresolved(status, fingerprint))

    assert decision.status == PROGRESSING


@pytest.mark.parametrize("status", [UNKNOWN, AMBIGUOUS])
def test_unresolved_on_a_settled_page_is_stable_unknown(status):
    guard = ProgressGuard(limit=3)

    guard.record(unresolved(status, "a"))
    guard.record(unresolved(status, "a"))
    decision = guard.record(unresolved(status, "a"))

    assert decision.status == STABLE_UNKNOWN
    assert decision.state is None          # still no state — that is the point


def test_unknown_and_ambiguous_are_tracked_apart():
    """'We cannot tell' twice for different reasons is not a settled page."""
    guard = ProgressGuard(limit=3)

    guard.record(unresolved(UNKNOWN, "a"))
    guard.record(unresolved(AMBIGUOUS, "a"))
    decision = guard.record(unresolved(UNKNOWN, "a"))

    assert decision.status == PROGRESSING


def test_fingerprint_is_read_from_the_resolution_when_not_passed():
    guard = ProgressGuard(limit=2)
    guard.record(resolved("MAILBOX", "fp1"))
    decision = guard.record(resolved("MAILBOX", "fp1"))

    assert decision.fingerprint == "fp1"
    assert decision.status == STUCK


def test_reset_clears_history_between_attempts():
    guard = ProgressGuard(limit=2)
    guard.record(resolved("PASSWORD_ENTRY", "a"))
    guard.reset()
    decision = guard.record(resolved("PASSWORD_ENTRY", "a"))

    assert guard.history == (("PASSWORD_ENTRY", "a"),)
    assert decision.status == PROGRESSING


def test_record_reports_and_never_raises():
    guard = ProgressGuard(limit=2)
    guard.record(resolved("X", "a"))

    decision = guard.record(resolved("X", "a"))        # a stall

    assert decision.status == STUCK                     # returned, not raised
    assert decision.history == (("X", "a"), ("X", "a"))


def test_limit_below_two_is_rejected():
    with pytest.raises(ValueError, match="at least 2"):
        ProgressGuard(limit=1)
