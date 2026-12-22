"""Navigator — decides WHEN the other pieces run. Nothing else.

    Registry -> Probe -> Resolver -> ProgressGuard -> ActionExecutor -> Escalation

The loop is deliberately dull, because every interesting decision already has an
owner. The navigator does **not** decide:

    * how a state is detected            (StateProbe / StateResolver)
    * whether a locator matches          (Locators / ActionExecutor)
    * whether a click is contained       (ActionExecutor)
    * whether the flow has stalled       (ProgressGuard)
    * what BLOCKED means for the row     (RecoveryManager)

Keeping that line is what stops this becoming ``login_checker`` version two.

**Expectations are sets, not single screens.** Microsoft legitimately branches —
submitting a password can land on the mailbox, a "stay signed in?" card, a code
prompt or a block screen — so an act declares every state it may reasonably
produce. An observation outside that set is recorded as
``UNEXPECTED_TRANSITION`` and **is not terminal**: A/B screens are the reason
this architecture exists. It feeds back through the normal probe/resolve/guard
cycle, and if the flow really is not moving, ``ProgressGuard`` says so.
"""

import time
from dataclasses import dataclass, field

from mail_engine.config import UI_LOGIN_ACTION_INTERVAL, UI_LOGIN_PAGE_TIMEOUT, UI_POLL_INTERVAL
from mail_engine.locators import state_probe
from mail_engine.locators.action_executor import ActionExecutor
from mail_engine.locators.escalation import escalate
from mail_engine.locators.progress_guard import ProgressGuard
from mail_engine.locators.state_registry import StateRegistry
from mail_engine.locators.state_resolver import RESOLVED, resolve
from mail_engine.locators.transition_trace import TransitionTrace
from mail_engine.recovery.exceptions import LoginFailedError

REACHED = "REACHED"
ESCALATED = "ESCALATED"
TIMED_OUT = "TIMED_OUT"

EXPECTED_TRANSITION = "EXPECTED_TRANSITION"
UNEXPECTED_TRANSITION = "UNEXPECTED_TRANSITION"


@dataclass(frozen=True)
class NavigationOutcome:
    """Where navigation ended, and the whole path it took to get there."""

    status: str
    state: str | None = None
    error: Exception | None = None
    trace: TransitionTrace | None = None
    detail: str = ""


@dataclass
class _Expectation:
    """What the last action said should happen next."""

    action: str
    index: int = -1
    expect: tuple = field(default_factory=tuple)
    expect_not: tuple = field(default_factory=tuple)

    def judge(self, state):
        if self.expect_not and state in self.expect_not:
            return UNEXPECTED_TRANSITION
        if self.expect and state not in self.expect:
            return UNEXPECTED_TRANSITION
        return EXPECTED_TRANSITION


class Navigator:
    def __init__(self, driver, locators, registry=None, executor=None, guard=None,
                 trace=None, probe=None, clock=None, sleep=None, poll=UI_POLL_INTERVAL,
                 transition_timeout=UI_LOGIN_ACTION_INTERVAL):
        self.driver = driver
        self.locators = locators
        self.registry = registry or StateRegistry()
        self.executor = executor or ActionExecutor(driver, locators)
        self.guard = guard or ProgressGuard()
        self.trace = trace or TransitionTrace()
        self._probe = probe or state_probe
        self._clock = clock or time.monotonic
        self._sleep = sleep or time.sleep
        self.poll = poll
        if transition_timeout <= 0:
            raise ValueError("transition_timeout must be positive")
        self.transition_timeout = transition_timeout

        self._rules = self.registry.rules()
        self._phrases = self.registry.phrase_map()
        self._css_probes = self.registry.css_probe_map(locators)

    # ------------------------------------------------------------------
    def run(self, values=None, timeout=UI_LOGIN_PAGE_TIMEOUT):
        """Drive the page until it resolves somewhere final, or time runs out."""
        deadline = self._clock() + timeout
        pending = None
        observed = None

        while self._clock() < deadline:
            snapshot = observed or self._probe.capture(self.driver, self._phrases, self._css_probes)
            observed = None
            resolution = resolve(snapshot, self._rules)
            progress = self.guard.record(resolution, snapshot.get("fingerprint", ""))
            self.trace.record(resolution, progress)
            here = self.trace.last_index

            if pending is not None:
                # The judgment belongs to the step that ACTED, not to the one
                # that revealed the outcome. Recorded, then dropped: an
                # unexpected screen is a diagnostic, not a verdict.
                self.trace.complete(transition=pending.judge(resolution.state),
                                    index=pending.index)
                pending = None

            error = escalate(resolution, progress, self._rules, self.trace)
            if error is not None:
                return NavigationOutcome(ESCALATED, resolution.state, error, self.trace,
                                         getattr(error, "detail", ""))

            if resolution.status != RESOLVED:
                self._sleep(self.poll)
                continue

            act = (self._rules.get(resolution.state) or {}).get("act") or {}
            if act.get("kind") == "done":
                return NavigationOutcome(REACHED, resolution.state, None, self.trace,
                                         act.get("reason", ""))
            if not act:
                self._sleep(self.poll)
                continue

            result = self.executor.execute(act, values or {})
            self.trace.complete(action=self._label(act), result=result.status, index=here)
            pending = _Expectation(
                action=self._label(act), index=here,
                expect=tuple(act.get("expect") or ()),
                expect_not=tuple(act.get("expect_not") or ()),
            )
            observed = self._wait_after_action(snapshot, resolution.state, deadline)

        return NavigationOutcome(
            TIMED_OUT, None,
            LoginFailedError(detail=f"navigation deadline reached [{' -> '.join(self.trace.path())}]"),
            self.trace, f"no terminal state within {timeout:g}s",
        )

    def _wait_after_action(self, before, state, deadline):
        """Wait for a transition or a quiet window before repeating an act.

        Page progress extends the quiet window, but the whole login deadline
        remains authoritative. Only the outer loop records and judges the next
        observation, so no intermediate loading frame can trigger a second act.
        """
        last = before
        signature = (before.get("url"), before.get("fingerprint"))
        quiet_since = self._clock()
        while True:
            now = self._clock()
            remaining = min(deadline - now, quiet_since + self.transition_timeout - now)
            if remaining <= 0:
                break
            self._sleep(min(self.poll, remaining))
            last = self._probe.capture(self.driver, self._phrases, self._css_probes)
            resolution = resolve(last, self._rules)
            if resolution.state != state or resolution.status != RESOLVED:
                break
            next_signature = (last.get("url"), last.get("fingerprint"))
            if next_signature != signature:
                signature = next_signature
                quiet_since = self._clock()
        return last

    # ------------------------------------------------------------------
    @staticmethod
    def _label(act):
        target = act.get("locator") or act.get("condition") or ""
        return f"{act.get('kind')} {target}".strip()
