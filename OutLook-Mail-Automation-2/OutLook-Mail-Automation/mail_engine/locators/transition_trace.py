"""TransitionTrace — the whole path of one login attempt, not just its last state.

When a navigator fails in production the useful question is "how did it get
here?", which a single final state cannot answer. The trace survives the entire
attempt and records, per step: timestamp, state, fingerprint, why that state was
chosen, the action taken, and what came back.

    EMAIL_ENTRY     -> PASSWORD_CHOICE
    PASSWORD_CHOICE -> PASSWORD_ENTRY
    PASSWORD_ENTRY  -> OTP_CODE

Pure record-keeping: it never decides anything, and it holds no driver.
"""

import time
from dataclasses import dataclass


@dataclass(frozen=True)
class Transition:
    """One observation and whatever was done about it."""

    timestamp: float
    state: str | None
    status: str
    fingerprint: str
    reason: str
    progress: str = ""
    action: str | None = None
    result: str | None = None
    # How the NEXT observation compared with this act's declared expectations.
    # Separate from `result`, which is what the executor did here.
    transition: str | None = None


class TransitionTrace:
    """Ordered transitions for a single login attempt.

    ``clock`` is injectable so tests stay deterministic; production passes
    nothing and gets wall time.
    """

    def __init__(self, clock=None, started_at=None):
        self._clock = clock or time.time
        self._started = self._clock() if started_at is None else started_at
        self._transitions = []

    def __len__(self):
        return len(self._transitions)

    @property
    def transitions(self):
        return tuple(self._transitions)

    def record(self, resolution, progress=None, action=None, result=None):
        """Append one step. Returns the ``Transition`` just recorded."""
        evidence = getattr(resolution, "evidence", None) or {}
        transition = Transition(
            timestamp=round(self._clock() - self._started, 3),
            state=getattr(resolution, "state", None),
            status=getattr(resolution, "status", "") or "",
            fingerprint=evidence.get("fingerprint", ""),
            reason=getattr(resolution, "reason", "") or "",
            progress=getattr(progress, "status", "") or "",
            action=action,
            result=result,
        )
        self._transitions.append(transition)
        return transition

    def complete(self, action=None, result=None, transition=None, index=-1):
        """Fill in fields on an already-recorded step.

        ``index`` targets an earlier step, because an act's expectation can
        only be judged once the *next* observation arrives — and the judgment
        belongs to the step that acted, not to the one that revealed it.
        """
        if not self._transitions:
            return None
        try:
            previous = self._transitions[index]
        except IndexError:
            return None
        updated = Transition(
            timestamp=previous.timestamp, state=previous.state, status=previous.status,
            fingerprint=previous.fingerprint, reason=previous.reason,
            progress=previous.progress,
            action=previous.action if action is None else action,
            result=previous.result if result is None else result,
            transition=previous.transition if transition is None else transition,
        )
        self._transitions[index] = updated
        return updated

    @property
    def last_index(self):
        """Index of the most recent step, for a later ``complete``."""
        return len(self._transitions) - 1

    def path(self):
        """State names in order, collapsing consecutive repeats.

        Repeats are the page settling; the path is about where the flow went.
        """
        names, previous = [], object()
        for transition in self._transitions:
            name = transition.state or transition.status or "UNRESOLVED"
            if name != previous:
                names.append(name)
                previous = name
        return tuple(names)

    def render(self):
        """The block a human reads when an attempt failed."""
        if not self._transitions:
            return "(no transitions recorded)"

        lines = [" -> ".join(self.path()), ""]
        for transition in self._transitions:
            label = transition.state or transition.status or "UNRESOLVED"
            lines.append(f"{transition.timestamp:8.3f}s  {label}")
            if transition.fingerprint:
                lines.append(f"           fingerprint={transition.fingerprint}")
            if transition.reason:
                lines.append(f"           because={transition.reason}")
            if transition.progress:
                lines.append(f"           progress={transition.progress}")
            if transition.action:
                lines.append(f"           action={transition.action}")
            if transition.result:
                lines.append(f"           result={transition.result}")
            if transition.transition:
                lines.append(f"           observed={transition.transition}")
        return "\n".join(lines)
