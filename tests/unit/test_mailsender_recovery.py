"""
Integration tests: RecoveryManager/RetryManager wired into MailSender.

Goal = **behavioural parity**. The feature flag OFF path must behave exactly as
before; the ON path must make identical decisions (same attempt counts, same
abort thresholds, same limit cadence) while additionally emitting RecoveryEvents.

MailSender is exercised via ``__new__`` with fakes so no browser/DB is needed —
we test the decision wiring in ``_retry_find`` and the policy hooks directly.

Run:  .venv/Scripts/python.exe -m pytest tests/unit/test_mailsender_recovery.py -q
"""

from __future__ import annotations

from mail_engine.automation.sender_worker import MailSender
from mail_engine.recovery import ActionKind, RecoveryManager


class FakeUtils:
    """safe_find_any that returns None for the first *fail_times* calls."""

    def __init__(self, fail_times: int, dismisses: bool = False) -> None:
        self.fail_times = fail_times
        self.calls = 0
        self.dismisses = dismisses
        self.sweeps = 0

    def safe_find_any(self, locators, timeout=10, skip_loading_check=False):
        self.calls += 1
        return None if self.calls <= self.fail_times else f"EL@{self.calls}"

    def dismiss_known_overlays(self, locators=None, timeout=2):
        """No interstitial by default, so attempt counts stay at legacy parity."""
        self.sweeps += 1
        return self.dismisses


class FakeLoc:
    def get_locators(self, key):
        return [("css", key)]

    def get_js_inject_safe(self, key):
        return None  # no JS fallback by default


class FakeDriver:
    def execute_script(self, *a, **k):
        return None


def make_sender(enable: bool, fail_times: int, dismisses: bool = False) -> MailSender:
    """A MailSender wired only enough to exercise _retry_find (no __init__)."""
    s = MailSender.__new__(MailSender)
    s.utils = FakeUtils(fail_times, dismisses)
    s.loc = FakeLoc()
    s.driver = FakeDriver()
    s.current_email = "x@y.com"
    s.recovery_events = []
    s._recovery_enabled = enable
    s._recovery = RecoveryManager() if enable else None
    return s


# ---------------------------------------------------------------------------
# Attempt-count parity (the core behavioural-equivalence claim)
# ---------------------------------------------------------------------------
def test_find_element_attempt_count_parity_all_fail():
    legacy = make_sender(False, 99)
    assert legacy._retry_find("BODY_FIELD", retries=2) is None
    assert legacy.utils.calls == 2

    v1 = make_sender(True, 99)
    assert v1._retry_find("BODY_FIELD", retries=2) is None
    assert v1.utils.calls == 2                     # identical number of finds


def test_find_recipient_attempt_count_parity_all_fail():
    legacy = make_sender(False, 99)
    legacy._retry_find("BCC_FIELD", timeout=2.0, retries=5, recipient=True)
    assert legacy.utils.calls == 5

    v1 = make_sender(True, 99)
    v1._retry_find("BCC_FIELD", timeout=2.0, retries=5, recipient=True)
    assert v1.utils.calls == 5                     # find_recipient policy == 5


def test_find_succeeds_second_attempt_parity():
    legacy = make_sender(False, 1)   # first None, second found
    v1 = make_sender(True, 1)
    assert legacy._retry_find("SUBJECT_FIELD", retries=2) is not None
    assert v1._retry_find("SUBJECT_FIELD", retries=2) is not None
    assert legacy.utils.calls == v1.utils.calls == 2


# ---------------------------------------------------------------------------
# Feature-flag gating
# ---------------------------------------------------------------------------
def test_flag_off_never_touches_recovery():
    legacy = make_sender(False, 1)
    assert legacy._retry_find("BODY_FIELD", retries=2) is not None
    assert legacy._recovery is None
    assert legacy.recovery_events == []            # no events on the legacy path


def test_flag_on_emits_one_event_when_recovered():
    v1 = make_sender(True, 1)                       # recovers on 2nd attempt
    assert v1._retry_find("BODY_FIELD", retries=2) is not None
    assert len(v1.recovery_events) == 1            # exactly one per recovery
    ev = v1.recovery_events[0]
    assert ev.success is True and ev.policy == "find_element" and ev.attempt == 2


def test_flag_on_emits_one_event_when_exhausted():
    v1 = make_sender(True, 99)
    assert v1._retry_find("BODY_FIELD", retries=2) is None
    assert len(v1.recovery_events) == 1
    assert v1.recovery_events[0].success is False


def test_flag_on_no_event_when_first_attempt_succeeds():
    v1 = make_sender(True, 0)                        # found immediately
    assert v1._retry_find("BODY_FIELD", retries=2) is not None
    assert v1.utils.calls == 1
    assert v1.recovery_events == []                 # no recovery → no event


# ---------------------------------------------------------------------------
# JS fallback preserved on both paths (the extraction is behaviour-neutral)
# ---------------------------------------------------------------------------
def test_js_fallback_preserved_legacy_and_v1():
    for enable in (False, True):
        s = make_sender(enable, 99)
        s.loc.get_js_inject_safe = lambda key: "return document.body"
        s.driver.execute_script = lambda script: "JS_EL"
        assert s._retry_find("BODY_FIELD", retries=2) == "JS_EL"
        assert s.utils.calls == 2                   # standard attempts unchanged
    # On the v1 path the exhausted-retry event still fires once (JS is a separate
    # last-resort mechanism, not part of the retry decision).
    v1 = make_sender(True, 99)
    v1.loc.get_js_inject_safe = lambda key: "return document.body"
    v1.driver.execute_script = lambda script: "JS_EL"
    v1._retry_find("BODY_FIELD", retries=2)
    assert len(v1.recovery_events) == 1 and v1.recovery_events[0].success is False


# ---------------------------------------------------------------------------
# Decision parity for the send-loop hooks (policy wired == legacy behaviour)
# ---------------------------------------------------------------------------
def test_session_failure_threshold_matches_legacy():
    rec = make_sender(True, 0)._recovery
    assert rec.on_session_failure(1, 2).kind is ActionKind.CONTINUE
    assert rec.on_session_failure(2, 2).kind is ActionKind.CONTINUE
    abort = rec.on_session_failure(3, 4)
    assert abort.kind is ActionKind.ABORT_SENDER and abort.mark_status == "4"
    # 0-sent abort stamps nothing — the caller marks PENDING (legacy parity).
    assert rec.on_session_failure(3, 0).mark_status is None


def test_limit_check_cadence_matches_legacy_formula():
    send = make_sender(True, 0)._recovery.send
    for i in range(1, 41):
        assert send.should_check_limit(i) is ((i % 5 == 1) or (i <= 3))


# ---------------------------------------------------------------------------
# clear_input — the shared "clean the box before paste" wrapper
# ---------------------------------------------------------------------------
def test_clear_input_sends_ctrl_a_delete():
    from selenium.webdriver.common.keys import Keys
    from mail_engine.utils.selenium_input import clear_input

    calls = []

    class FakeEl:
        def send_keys(self, *args):
            calls.append(args)

    assert clear_input(FakeEl()) is True
    # CONTROL is released before DELETE: sent together, Selenium keeps the
    # modifier held and DELETE becomes Ctrl+Delete ("delete one word forward"),
    # which leaves everything but the first word in a contenteditable body.
    assert calls == [(Keys.CONTROL, "a"), (Keys.DELETE,)]


def test_clear_input_never_raises():
    from mail_engine.utils.selenium_input import clear_input

    class BadEl:
        def send_keys(self, *a):
            raise RuntimeError("boom")

    assert clear_input(BadEl()) is False   # best-effort: returns False, no raise


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))


# ---------------------------------------------------------------------------
# Interstitial sweep before giving up on a field (both flag paths)
# ---------------------------------------------------------------------------
def test_missing_element_sweeps_overlays_before_js_fallback():
    """A card covering the mailbox is cleared, then the field is found."""
    for enable in (False, True):
        # Fails the standard attempts, succeeds on the post-sweep lookup.
        s = make_sender(enable, fail_times=2, dismisses=True)
        assert s._retry_find("NEW_MAIL", retries=2) == "EL@3"
        assert s.utils.sweeps == 1


def test_no_extra_lookup_when_sweep_finds_nothing():
    """Nothing dismissed → attempt counts stay exactly at legacy parity."""
    for enable in (False, True):
        s = make_sender(enable, fail_times=99, dismisses=False)
        assert s._retry_find("NEW_MAIL", retries=2) is None
        assert s.utils.calls == 2          # unchanged from before the sweep
        assert s.utils.sweeps == 1


def test_sweep_runs_before_js_fallback_not_after():
    """JS injection stays the last resort, after the overlay sweep failed."""
    s = make_sender(False, fail_times=99, dismisses=False)
    s.loc.get_js_inject_safe = lambda key: "return document.body"
    s.driver.execute_script = lambda script: "JS_EL"
    assert s._retry_find("BODY_FIELD", retries=2) == "JS_EL"
    assert s.utils.sweeps == 1
