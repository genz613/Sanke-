"""TransitionTrace keeps the whole path of an attempt, not just its last state."""

from mail_engine.locators.progress_guard import PROGRESSING, STUCK, ProgressDecision
from mail_engine.locators.state_resolver import RESOLVED, UNKNOWN, Resolution
from mail_engine.locators.transition_trace import TransitionTrace


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def tick(self, seconds):
        self.now += seconds
        return self.now


def resolved(state, fingerprint="fp", reason="phrase-match"):
    return Resolution(status=RESOLVED, state=state, reason=reason,
                      evidence={"fingerprint": fingerprint})


def test_path_shows_where_the_flow_went():
    trace = TransitionTrace(clock=Clock())
    trace.record(resolved("EMAIL_ENTRY"))
    trace.record(resolved("PASSWORD_CHOICE"))
    trace.record(resolved("PASSWORD_ENTRY"))
    trace.record(resolved("OTP_CODE"))

    assert trace.path() == ("EMAIL_ENTRY", "PASSWORD_CHOICE", "PASSWORD_ENTRY", "OTP_CODE")


def test_consecutive_repeats_collapse_in_the_path_but_not_in_the_record():
    """Repeats are the page settling; the path is about movement."""
    trace = TransitionTrace(clock=Clock())
    for fingerprint in ("a", "b", "c"):
        trace.record(resolved("PASSWORD_ENTRY", fingerprint))
    trace.record(resolved("MAILBOX"))

    assert trace.path() == ("PASSWORD_ENTRY", "MAILBOX")
    assert len(trace) == 4                       # every observation kept


def test_each_transition_carries_timestamp_state_fingerprint_reason_and_progress():
    clock = Clock()
    trace = TransitionTrace(clock=clock)
    clock.tick(1.5)

    trace.record(
        resolved("PASSWORD_ENTRY", "fp9", reason="structural-confirmation"),
        ProgressDecision(status=PROGRESSING),
        action="fill PASSWORD_FIELD",
        result="ok",
    )
    transition = trace.transitions[0]

    assert transition.timestamp == 1.5
    assert transition.state == "PASSWORD_ENTRY"
    assert transition.fingerprint == "fp9"
    assert transition.reason == "structural-confirmation"
    assert transition.progress == PROGRESSING
    assert transition.action == "fill PASSWORD_FIELD"
    assert transition.result == "ok"


def test_unresolved_observations_are_recorded_under_their_status():
    trace = TransitionTrace(clock=Clock())
    trace.record(Resolution(status=UNKNOWN))

    assert trace.path() == ("UNKNOWN",)
    assert trace.transitions[0].state is None


def test_complete_attaches_the_outcome_to_the_step_already_recorded():
    trace = TransitionTrace(clock=Clock())
    trace.record(resolved("PASSWORD_CHOICE"))

    trace.complete(action="click USE_PASSWORD", result="rendered PASSWORD_ENTRY")

    assert len(trace) == 1                       # updated, not appended
    assert trace.transitions[0].action == "click USE_PASSWORD"
    assert trace.transitions[0].result == "rendered PASSWORD_ENTRY"


def test_complete_on_an_empty_trace_is_a_no_op():
    assert TransitionTrace(clock=Clock()).complete(action="x") is None


def test_render_is_readable_after_a_failed_attempt():
    clock = Clock()
    trace = TransitionTrace(clock=clock)
    trace.record(resolved("EMAIL_ENTRY", "fp1"), action="fill EMAIL_FIELD", result="ok")
    clock.tick(2)
    trace.record(resolved("OTP_CODE", "fp2"), ProgressDecision(status=STUCK))

    text = trace.render()

    assert text.startswith("EMAIL_ENTRY -> OTP_CODE")
    assert "fingerprint=fp1" in text and "fingerprint=fp2" in text
    assert "action=fill EMAIL_FIELD" in text
    assert f"progress={STUCK}" in text


def test_empty_trace_renders_without_raising():
    assert TransitionTrace(clock=Clock()).render() == "(no transitions recorded)"
