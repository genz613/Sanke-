"""Navigator orchestration, browser-free.

The navigator decides *when* components run, so these tests drive it with a
scripted probe and a recording executor. What the probe or executor do with a
real page is covered by their own suites.
"""

from unittest.mock import Mock

import pytest

from mail_engine.locators.action_executor import OK, OUT_OF_CONTAINER, ExecutionResult
from mail_engine.locators.navigator import (
    ESCALATED,
    EXPECTED_TRANSITION,
    REACHED,
    TIMED_OUT,
    UNEXPECTED_TRANSITION,
    Navigator,
)
from mail_engine.locators.progress_guard import ProgressGuard
from mail_engine.locators.transition_trace import TransitionTrace
from mail_engine.recovery.exceptions import (
    AccountBlockedError,
    LoginFailedError,
    NeedsVerificationError,
)

RULES = {
    "PASSWORD_CHOICE": {
        "rank": 20, "any_text": ["use your password"],
        "act": {"kind": "click", "locator": "USE_PASSWORD",
                "expect": ("PASSWORD_ENTRY", "OTP_CODE")},
    },
    "PASSWORD_ENTRY": {
        "rank": 20, "any_text": ["enter your password"],
        "act": {"kind": "fill", "locator": "PASSWORD_FIELD", "from": "password",
                "expect": ("MAILBOX", "STAY_SIGNED_IN")},
    },
    "MAILBOX": {"rank": 1, "any_text": ["new mail"],
                "act": {"kind": "done", "reason": "mailbox ready"}},
    "OTP_CODE": {
        "rank": 10, "any_text": ["enter the code"], "absent_locator": [],
        "act": {"kind": "terminal", "condition": "verification", "verification_kind": "otp"},
    },
    "ACCOUNT_BLOCKED": {
        "rank": 5, "any_text": ["account has been locked"], "absent_locator": [],
        "act": {"kind": "terminal", "condition": "blocked"},
    },
    "DOWNLOAD_APP_CARD": {
        "rank": 60, "any_text": ["download the free app"],
        "act": {"kind": "dismiss", "container": "CARD", "locator": "CARD_CLOSE",
                "expect_not": ("DOWNLOAD_APP_CARD",)},
    },
}


class ScriptedProbe:
    """Yields one snapshot per capture, repeating the last one forever."""

    def __init__(self, *states):
        self.script = list(states)
        self.captures = 0

    def capture(self, driver, phrases, css_probes):
        self.captures += 1
        state = self.script[min(self.captures - 1, len(self.script) - 1)]
        text = RULES[state]["any_text"][0] if state in RULES else ""
        return {
            "url": "https://login.live.com/x", "host": "login.live.com",
            "scope": {"kind": "main", "active": False},
            "text": text, "text_len": len(text),
            "hits": {state: [text]} if state in RULES else {},
            "visible": {}, "fingerprint": f"fp-{state}",
        }


class RecordingExecutor:
    def __init__(self, result=None):
        self.calls = []
        self.result = result or ExecutionResult(OK, "done")

    def execute(self, act, values=None):
        self.calls.append((act, values))
        return self.result


class FakeClock:
    """Advances one second per read, so deadlines are deterministic."""

    def __init__(self):
        self.now = 0

    def __call__(self):
        self.now += 1
        return self.now


def navigator(probe, executor=None, registry_rules=None, **kwargs):
    registry = Mock()
    registry.rules.return_value = registry_rules or RULES
    registry.phrase_map.return_value = {}
    registry.css_probe_map.return_value = {}
    return Navigator(
        driver=Mock(), locators=Mock(), registry=registry,
        executor=executor or RecordingExecutor(),
        guard=ProgressGuard(limit=3), trace=TransitionTrace(clock=lambda: 0.0),
        probe=probe, sleep=kwargs.pop("sleep", lambda _: None),
        clock=kwargs.pop("clock", FakeClock()),
        **kwargs,
    )


# ------------------------------------------------------------------- happy path
def test_walks_states_until_a_done_act():
    probe = ScriptedProbe("PASSWORD_CHOICE", "PASSWORD_ENTRY", "MAILBOX")
    executor = RecordingExecutor()
    nav = navigator(probe, executor)

    outcome = nav.run({"password": "pw"})

    assert outcome.status == REACHED and outcome.state == "MAILBOX"
    assert [act["locator"] for act, _ in executor.calls] == ["USE_PASSWORD", "PASSWORD_FIELD"]
    assert outcome.trace.path() == ("PASSWORD_CHOICE", "PASSWORD_ENTRY", "MAILBOX")


def test_values_are_handed_to_the_executor_not_interpreted():
    probe = ScriptedProbe("PASSWORD_ENTRY", "MAILBOX")
    executor = RecordingExecutor()

    navigator(probe, executor).run({"password": "hunter2"})

    assert executor.calls[0][1] == {"password": "hunter2"}


# ---------------------------------------------------------------- expectations
def test_a_branch_inside_the_expected_set_is_an_expected_transition():
    """PASSWORD_CHOICE may legitimately land on PASSWORD_ENTRY or OTP_CODE."""
    probe = ScriptedProbe("PASSWORD_CHOICE", "OTP_CODE")
    nav = navigator(probe)

    outcome = nav.run()

    judgments = [t.transition for t in outcome.trace.transitions if t.transition]
    assert EXPECTED_TRANSITION in judgments
    assert isinstance(outcome.error, NeedsVerificationError)


def test_a_screen_outside_the_expected_set_is_recorded_not_fatal():
    probe = ScriptedProbe("PASSWORD_CHOICE", "DOWNLOAD_APP_CARD", "MAILBOX")
    nav = navigator(probe)

    outcome = nav.run()

    assert UNEXPECTED_TRANSITION in [t.transition for t in outcome.trace.transitions]
    assert outcome.status == REACHED          # kept going, A/B screens are normal


def test_expect_not_catches_a_dismiss_that_did_not_take():
    # The card remains past the transition budget, not merely for one poll.
    probe = ScriptedProbe(*(["DOWNLOAD_APP_CARD"] * 8), "MAILBOX")
    nav = navigator(probe)

    outcome = nav.run()

    assert UNEXPECTED_TRANSITION in [t.transition for t in outcome.trace.transitions]
    assert outcome.status == ESCALATED
    assert isinstance(outcome.error, LoginFailedError)


def test_a_failed_action_is_recorded_on_the_transition():
    probe = ScriptedProbe("DOWNLOAD_APP_CARD", "MAILBOX")
    executor = RecordingExecutor(ExecutionResult(OUT_OF_CONTAINER, "CARD_CLOSE", "outside"))
    nav = navigator(probe, executor)

    outcome = nav.run()

    assert OUT_OF_CONTAINER in [t.result for t in outcome.trace.transitions if t.result]


# ----------------------------------------------------------------- escalation
def test_a_terminal_state_escalates_with_the_path_attached():
    probe = ScriptedProbe("PASSWORD_CHOICE", "ACCOUNT_BLOCKED")
    nav = navigator(probe)

    outcome = nav.run()

    assert outcome.status == ESCALATED
    assert isinstance(outcome.error, AccountBlockedError)
    assert "PASSWORD_CHOICE -> ACCOUNT_BLOCKED" in outcome.error.detail


def test_a_settled_unknown_page_escalates_through_the_progress_guard():
    """An unreadable page that stops changing is STABLE_UNKNOWN, not a guess."""
    probe = ScriptedProbe("UNREADABLE")          # matches no rule, stable fingerprint
    nav = navigator(probe)

    outcome = nav.run(timeout=1000)

    assert outcome.status == ESCALATED
    assert isinstance(outcome.error, LoginFailedError)


def test_the_navigator_never_executes_on_an_unresolved_page():
    executor = RecordingExecutor()
    navigator(ScriptedProbe("UNREADABLE"), executor).run()

    assert executor.calls == []


# --------------------------------------------------------------------- limits
def test_the_deadline_ends_the_loop_with_the_trace_intact():
    nav = navigator(ScriptedProbe("PASSWORD_CHOICE"))
    nav.guard = ProgressGuard(limit=99)          # keep the guard out of the way

    outcome = nav.run(timeout=5)

    assert outcome.status == TIMED_OUT
    assert isinstance(outcome.error, LoginFailedError)
    assert "PASSWORD_CHOICE" in outcome.error.detail


def test_action_waits_for_a_delayed_transition_without_clicking_again():
    class ManualClock:
        now = 0.0

        def __call__(self):
            return self.now

        def sleep(self, seconds):
            self.now += seconds

    clock = ManualClock()

    class DelayedProbe:
        captures = 0

        def capture(self, driver, phrases, css_probes):
            self.captures += 1
            state = "PASSWORD_ENTRY" if clock.now < 2 else "MAILBOX"
            label = RULES[state]["any_text"][0]
            return {
                "url": "https://login.live.com/" if state == "PASSWORD_ENTRY" else "https://outlook.live.com/mail/",
                "host": "login.live.com" if state == "PASSWORD_ENTRY" else "outlook.live.com",
                "scope": {"kind": "main", "active": False},
                "text": label, "text_len": len(label), "hits": {state: [label]},
                "visible": {}, "fingerprint": f"fp-{state}",
            }

    executor = RecordingExecutor()
    probe = DelayedProbe()
    nav = navigator(probe, executor, clock=clock, sleep=clock.sleep,
                    poll=0.2, transition_timeout=3)

    outcome = nav.run({"password": "pw"}, timeout=5)

    assert outcome.status == REACHED
    assert len(executor.calls) == 1
    assert probe.captures > 2
    assert clock.now >= 2


def test_fingerprint_progress_extends_the_transition_wait():
    class ManualClock:
        now = 0.0

        def __call__(self):
            return self.now

        def sleep(self, seconds):
            self.now += seconds

    clock = ManualClock()

    class LoadingProbe:
        def capture(self, driver, phrases, css_probes):
            state = "PASSWORD_ENTRY" if clock.now < 2 else "MAILBOX"
            label = RULES[state]["any_text"][0]
            return {
                "url": "https://login.live.com/", "host": "login.live.com",
                "scope": {"kind": "main", "active": False},
                "text": label, "text_len": len(label), "hits": {state: [label]},
                "visible": {}, "fingerprint": f"fp-{clock.now:.1f}",
            }

    executor = RecordingExecutor()
    nav = navigator(LoadingProbe(), executor, clock=clock, sleep=clock.sleep,
                    poll=0.2, transition_timeout=0.5)

    assert nav.run({"password": "pw"}, timeout=5).status == REACHED
    assert len(executor.calls) == 1


def test_navigator_does_not_classify_or_name_a_sender_status():
    import mail_engine.locators.navigator as module

    body = open(module.__file__, encoding="utf-8").read().split('"""', 2)[-1]
    for status in ("BLOCKED", "NEED_VERIFICATION", "NOT_LOGINED", "PENDING"):
        assert status not in body
    for leaked in ("find_element", "any_text", "contains(", "mark_sender"):
        assert leaked not in body


@pytest.mark.parametrize("state,error_type", [
    ("OTP_CODE", NeedsVerificationError),
    ("ACCOUNT_BLOCKED", AccountBlockedError),
])
def test_outcome_carries_the_typed_exception_for_recovery_to_map(state, error_type):
    outcome = navigator(ScriptedProbe(state)).run()

    assert isinstance(outcome.error, error_type)
