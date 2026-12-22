"""
Unit tests for the mail_engine.recovery subsystem.

Pure decision logic — no browser, no DB.  Targets ≥90% coverage of the new
package before any legacy retry code is removed.

Run:  .venv/Scripts/python.exe -m pytest tests/unit/test_recovery.py -q
Cov:  .venv/Scripts/python.exe -m coverage run -m pytest tests/unit/test_recovery.py
      .venv/Scripts/python.exe -m coverage report -m --include="*core/recovery*"
"""

from __future__ import annotations

import random

import pytest

from mail_engine.recovery import (
    AccountBlockedError,
    ActionKind,
    RecoveryEvent,
    BrowserCrashError,
    BrowserLaunchError,
    DailyLimitReachedError,
    DriverDeadError,
    ElementNotFoundError,
    LoginConnectionError,
    LoginFailedError,
    MarkStatus,
    MissingSubjectError,
    NeedsVerificationError,
    OperationTimeoutError,
    RecoveryAction,
    RecoveryContext,
    RecoveryManager,
    RetryManager,
    RetryPolicy,
    StaleElementError,
    UnexpectedPopupError,
)
from mail_engine.recovery.exceptions import AutomationError, ComposeError
from mail_engine.recovery.policies import (
    BrowserPolicy,
    ComposePolicy,
    LoginPolicy,
    PopupPolicy,
    SendPolicy,
    TimeoutPolicy,
)


# ---------------------------------------------------------------------------
# exceptions
# ---------------------------------------------------------------------------
def test_exception_carries_detail_and_cause():
    cause = ValueError("boom")
    err = AutomationError("something", cause=cause)
    assert err.detail == "something" and err.cause is cause
    assert str(err) == "something"


def test_exception_defaults_to_class_name():
    assert str(BrowserCrashError()) == "BrowserCrashError"


def test_popup_and_timeout_carry_keys():
    assert UnexpectedPopupError("ADD_RECIPIENTS").popup == "ADD_RECIPIENTS"
    assert OperationTimeoutError("post_login").operation == "post_login"


# ---------------------------------------------------------------------------
# actions
# ---------------------------------------------------------------------------
def test_mark_status_values_and_limit():
    assert MarkStatus.BLOCKED.value == "BLOCKED"
    assert MarkStatus.NOT_LOGINED.value == "NOT_LOGINED"
    assert MarkStatus.limit(12) == "L(12)"


def test_action_predicates():
    assert RecoveryAction.retry(2).should_retry is True
    assert RecoveryAction.cont().should_retry is False
    assert RecoveryAction.abort_sender().is_terminal is True
    assert RecoveryAction(ActionKind.STOP_LIMIT_REACHED).is_terminal is True
    assert RecoveryAction.retry(1).is_terminal is False


def test_action_factories_set_fields():
    a = RecoveryAction.retry(3, "r", backoff=1.5)
    assert a.kind is ActionKind.RETRY and a.retries_remaining == 3 and a.backoff_seconds == 1.5
    assert RecoveryAction.relaunch(mark_status="FAILED").mark_status == "FAILED"
    assert RecoveryAction.dismiss("X").popup == "X"
    assert RecoveryAction.skip(mark_status="FAILED").kind is ActionKind.SKIP
    assert RecoveryAction.defer(mark_status="NOT_LOGINED").kind is ActionKind.DEFER_RETRY
    assert RecoveryAction.fail("nope").kind is ActionKind.FAIL


# ---------------------------------------------------------------------------
# RetryManager / RetryPolicy
# ---------------------------------------------------------------------------
def test_default_policies_match_current_limits():
    rm = RetryManager()
    assert rm.policy("find_element").max_attempts == 2
    assert rm.policy("find_recipient").max_attempts == 5
    assert rm.policy("bcc_reveal").max_attempts == 3
    assert rm.policy("login_password").max_attempts == 5
    assert rm.policy("sender_session").max_attempts == 3
    assert rm.policy("folder_retry_loops").max_attempts == 5


def test_unknown_policy_raises():
    with pytest.raises(KeyError):
        RetryManager().policy("nope")


def test_decide_allows_within_limit_and_stops_after():
    rm = RetryManager()
    assert rm.decide("find_element", 1).should_retry is True
    assert rm.decide("find_element", 2).should_retry is True
    d = rm.decide("find_element", 3)
    assert d.should_retry is False and d.remaining == 0 and d.policy == "find_element"


def test_delay_for_constant_and_first_attempt_zero():
    p = RetryPolicy("x", max_attempts=5, base_delay=1.0)  # constant
    assert p.delay_for(1) == 0.0
    assert p.delay_for(2) == 1.0
    assert p.delay_for(3) == 1.0


def test_delay_for_exponential_backoff_with_cap():
    p = RetryPolicy("x", max_attempts=9, base_delay=1.0, backoff_factor=2.0, max_delay=5.0)
    assert p.delay_for(2) == 1.0
    assert p.delay_for(3) == 2.0
    assert p.delay_for(4) == 4.0
    assert p.delay_for(5) == 5.0    # capped


def test_delay_for_jitter_is_within_range():
    p = RetryPolicy("x", max_attempts=1, jitter=(2.0, 5.0))
    rng = random.Random(0)
    d = p.delay_for(1, rng)
    assert 2.0 <= d <= 5.0


def test_register_and_with_backoff():
    rm = RetryManager()
    rm.register(RetryPolicy("custom", max_attempts=4))
    assert rm.policy("custom").max_attempts == 4
    rm.with_backoff("custom", backoff_factor=3.0, max_delay=9.0)
    assert rm.policy("custom").backoff_factor == 3.0


def test_pacing_delay():
    rm = RetryManager(rng=random.Random(1))
    assert rm.pacing_delay("account_pacing") == 2.0        # base only
    stagger = rm.pacing_delay("worker_stagger")
    assert 2.0 <= stagger <= 5.0                            # jitter range


# ---------------------------------------------------------------------------
# BrowserPolicy
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("status,preserved", [
    (None, False), ("", False), ("LOGGED_IN", False), ("USED", False),
    ("BLOCKED", True), ("L(5)", True), ("R(3)", True), ("7", True),
])
def test_browser_preserves_status(status, preserved):
    assert BrowserPolicy().preserves_status(status) is preserved


def test_browser_launch_failure_marks_failed_only_on_retry():
    bp = BrowserPolicy()
    assert bp.on_launch_failure(is_retry=False).mark_status is None
    assert bp.on_launch_failure(is_retry=True).mark_status == "FAILED"
    # ...unless the row already holds a status worth preserving
    assert bp.on_launch_failure(is_retry=True, current_status="BLOCKED").mark_status is None


def test_browser_crash_relaunches():
    a = BrowserPolicy().on_crash(is_retry=True)
    assert a.kind is ActionKind.RELAUNCH_BROWSER and a.mark_status == "FAILED"


def test_browser_driver_dead_aborts_sender():
    assert BrowserPolicy().on_driver_dead().kind is ActionKind.ABORT_SENDER


# ---------------------------------------------------------------------------
# LoginPolicy
# ---------------------------------------------------------------------------
def test_login_classification():
    lp = LoginPolicy()
    assert lp.classify(AccountBlockedError()).mark_status == "BLOCKED"
    assert lp.classify(NeedsVerificationError()).mark_status == "NEED_VERIFICATION"
    assert lp.classify(LoginConnectionError()).kind is ActionKind.DEFER_RETRY
    assert lp.classify(LoginFailedError()).mark_status == "NOT_LOGINED"
    assert lp.on_process_exception().mark_status == "PENDING"


def test_login_blocked_and_verification_are_terminal():
    lp = LoginPolicy()
    assert lp.classify(AccountBlockedError()).kind is ActionKind.FAIL
    assert lp.classify(NeedsVerificationError()).kind is ActionKind.FAIL


def test_login_unknown_subtype_defers_as_pending():
    from mail_engine.recovery.exceptions import LoginError

    class WeirdLogin(LoginError):
        pass

    a = LoginPolicy().classify(WeirdLogin())
    assert a.kind is ActionKind.DEFER_RETRY and a.mark_status == "PENDING"


def test_pacing_delay_respects_max_delay_cap():
    rm = RetryManager()
    rm.register(RetryPolicy("capped", max_attempts=1, base_delay=10.0, max_delay=3.0))
    assert rm.pacing_delay("capped") == 3.0


# ---------------------------------------------------------------------------
# ComposePolicy
# ---------------------------------------------------------------------------
def test_compose_element_missing_retries_then_continues():
    cp = ComposePolicy()
    assert cp.on_element_missing("BODY", 1).kind is ActionKind.RETRY
    assert cp.on_element_missing("BODY", 2).kind is ActionKind.RETRY
    assert cp.on_element_missing("BODY", 3).kind is ActionKind.CONTINUE


def test_compose_recipient_field_uses_five_attempts():
    cp = ComposePolicy()
    assert cp.on_element_missing("BCC", 5, recipient=True).kind is ActionKind.RETRY
    assert cp.on_element_missing("BCC", 6, recipient=True).kind is ActionKind.CONTINUE


def test_compose_session_abort_at_three():
    cp = ComposePolicy()
    assert cp.on_session_failure(1, sent_count=2).kind is ActionKind.CONTINUE
    assert cp.on_session_failure(2, sent_count=2).kind is ActionKind.CONTINUE
    a = cp.on_session_failure(3, sent_count=4)
    assert a.kind is ActionKind.ABORT_SENDER and a.mark_status == "4"


def test_compose_session_abort_zero_sent_marks_nothing():
    a = ComposePolicy().on_session_failure(3, sent_count=0)
    assert a.kind is ActionKind.ABORT_SENDER and a.mark_status is None


# ---------------------------------------------------------------------------
# SendPolicy
# ---------------------------------------------------------------------------
def test_send_daily_limit():
    a = SendPolicy().on_daily_limit(9)
    assert a.kind is ActionKind.STOP_LIMIT_REACHED and a.mark_status == "L(9)"


def test_send_missing_subject():
    assert SendPolicy().on_missing_subject().kind is ActionKind.REFILL_AND_RESEND


@pytest.mark.parametrize("i,expected", [
    (1, True), (2, True), (3, True), (4, False), (5, False), (6, True), (11, True), (10, False),
])
def test_should_check_limit_cadence(i, expected):
    assert SendPolicy.should_check_limit(i) is expected


# ---------------------------------------------------------------------------
# PopupPolicy
# ---------------------------------------------------------------------------
def test_popup_known_and_unknown():
    pp = PopupPolicy()
    assert pp.is_known("ADD_RECIPIENTS") is True
    assert pp.dismissal_method("ADD_RECIPIENTS") == "click_or_escape"
    assert pp.dismissal_method("ATTACHMENT_REMINDER") == "click"
    assert pp.is_known("WAT") is False
    assert pp.dismissal_method("WAT") == "escape"   # safe fallback


def test_popup_resolve_returns_dismiss_action():
    a = PopupPolicy().resolve("DOWNLOAD_APP")
    assert a.kind is ActionKind.DISMISS_POPUP and a.popup == "DOWNLOAD_APP"


# ---------------------------------------------------------------------------
# TimeoutPolicy
# ---------------------------------------------------------------------------
def test_timeout_budgets():
    tp = TimeoutPolicy()
    assert tp.timeout_for("post_login") == 120.0
    assert tp.timeout_for("send_button") == 10.0
    assert tp.timeout_for("unknown") == 5.0        # default


def test_timeout_responses():
    tp = TimeoutPolicy()
    assert tp.on_timeout("post_login").kind is ActionKind.DEFER_RETRY
    assert tp.on_timeout("post_login").mark_status == "NOT_LOGINED"
    assert tp.on_timeout("send_button").kind is ActionKind.CONTINUE


# ---------------------------------------------------------------------------
# RecoveryManager routing
# ---------------------------------------------------------------------------
def test_recovery_context_defaults():
    ctx = RecoveryContext()
    assert ctx.is_retry is False and ctx.attempt == 1 and ctx.consecutive_failures == 0


def test_recovery_routes_browser_errors():
    rm = RecoveryManager()
    assert rm.resolve(BrowserLaunchError(), RecoveryContext(is_retry=True)).kind is ActionKind.SKIP
    assert rm.resolve(BrowserCrashError(), RecoveryContext()).kind is ActionKind.RELAUNCH_BROWSER
    assert rm.resolve(DriverDeadError()).kind is ActionKind.ABORT_SENDER


def test_recovery_routes_login_errors():
    rm = RecoveryManager()
    assert rm.resolve(AccountBlockedError()).mark_status == "BLOCKED"
    assert rm.resolve(LoginFailedError()).kind is ActionKind.DEFER_RETRY


def test_recovery_routes_send_errors():
    rm = RecoveryManager()
    assert rm.resolve(DailyLimitReachedError(), RecoveryContext(sent_count=7)).mark_status == "L(7)"
    assert rm.resolve(MissingSubjectError()).kind is ActionKind.REFILL_AND_RESEND


def test_recovery_routes_compose_errors():
    rm = RecoveryManager()
    assert rm.resolve(UnexpectedPopupError("ADD_RECIPIENTS")).kind is ActionKind.DISMISS_POPUP
    assert rm.resolve(ElementNotFoundError(), RecoveryContext(attempt=1)).kind is ActionKind.RETRY
    assert rm.resolve(StaleElementError(), RecoveryContext(attempt=9)).kind is ActionKind.CONTINUE
    assert rm.resolve(ComposeError()).kind is ActionKind.CONTINUE


def test_recovery_routes_timeout_and_unknown():
    rm = RecoveryManager()
    assert rm.resolve(OperationTimeoutError("post_login")).kind is ActionKind.DEFER_RETRY

    class Weird(AutomationError):
        pass

    assert rm.resolve(Weird()).kind is ActionKind.FAIL


def test_recovery_session_failure_passthrough():
    rm = RecoveryManager()
    assert rm.on_session_failure(3, 5).kind is ActionKind.ABORT_SENDER


# ---------------------------------------------------------------------------
# RecoveryEvent (audit record)
# ---------------------------------------------------------------------------
def test_recovery_event_from_action_captures_outcome():
    action = RecoveryAction.relaunch(reason="browser crashed", mark_status="FAILED")
    ev = RecoveryEvent.from_action(
        action, success=True, policy="browser", attempt=2, elapsed_ms=412.345,
        browser_id=3, folder="Grow More", sender="a@b.com",
    )
    assert ev.action == "relaunch_browser"
    assert ev.policy == "browser" and ev.attempt == 2 and ev.success is True
    assert ev.reason == "browser crashed"
    assert ev.elapsed_ms == 412.35            # rounded
    assert ev.browser_id == 3 and ev.folder == "Grow More" and ev.sender == "a@b.com"
    assert ev.timestamp > 0                     # auto-stamped


def test_recovery_event_defaults_and_log_line():
    ev = RecoveryEvent.from_action(RecoveryAction.cont("tolerated"), success=False)
    assert ev.browser_id is None and ev.attempt == 1 and ev.success is False
    line = ev.to_log_line()
    assert "[recovery] continue" in line and "FAILED" in line and "tolerated" in line
