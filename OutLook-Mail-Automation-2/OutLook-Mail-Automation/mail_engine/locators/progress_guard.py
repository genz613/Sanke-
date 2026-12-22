"""ProgressGuard — is the flow moving, stalled, or going in circles?

Tracks **state and fingerprint together, but not identically**. Same state is
not the same as no progress: a Microsoft screen can stay logically
``PASSWORD_ENTRY`` while its content changes (a spinner resolving, an inline
error appearing, a card re-rendering). Only a state whose *fingerprint* also
stops moving is actually stuck.

    same state + same fingerprint, repeatedly   -> STUCK
    same state + changing fingerprint           -> PROGRESSING (settling)
    revisited state with repeating fingerprints -> CYCLE
    UNKNOWN/AMBIGUOUS + changing fingerprint    -> PROGRESSING (keep observing)
    UNKNOWN/AMBIGUOUS + stable fingerprint      -> STABLE_UNKNOWN

``record`` returns a decision; it does not raise. Turning a decision into a
typed exception is the navigator's job (see ``escalation.py``), and turning that
exception into a sender status is ``RecoveryManager``'s. Each layer keeps its
own concern:

    Probe observes -> Resolver interprets -> Guard evaluates movement
    -> Navigator decides control flow -> RecoveryManager decides account policy
"""

from dataclasses import dataclass, field

from mail_engine.config import UI_LOGIN_MAX_ACTION_ATTEMPTS

PROGRESSING = "PROGRESSING"
STUCK = "STUCK"
CYCLE = "CYCLE"
STABLE_UNKNOWN = "STABLE_UNKNOWN"


@dataclass(frozen=True)
class ProgressDecision:
    """Movement, as observed — never a control-flow or account decision."""

    status: str
    state: str | None = None
    fingerprint: str = ""
    history: tuple = ()
    detail: str = ""

    @property
    def is_moving(self):
        return self.status == PROGRESSING


class ProgressGuard:
    """Bounded movement detector for one login attempt.

    ``limit`` reuses ``UI_LOGIN_MAX_ACTION_ATTEMPTS`` (3), the same bound
    ``_try_login_action`` already applies to repeated no-op clicks.
    """

    def __init__(self, limit=UI_LOGIN_MAX_ACTION_ATTEMPTS):
        if limit < 2:
            raise ValueError("limit must be at least 2 to compare observations")
        self.limit = limit
        self._history = []

    # ------------------------------------------------------------------
    @property
    def history(self):
        return tuple(self._history)

    def reset(self):
        """Start a fresh attempt; history never spans two logins."""
        self._history.clear()

    def record(self, resolution, fingerprint=""):
        """Add one observation and report what the sequence shows."""
        state = getattr(resolution, "state", None)
        status = getattr(resolution, "status", None)
        # UNKNOWN and AMBIGUOUS have no state, so they are tracked under their
        # status. That keeps "we cannot tell, repeatedly" distinguishable from
        # "we can tell, and it is not moving".
        key = state or status or "UNRESOLVED"
        resolved = state is not None

        if not fingerprint:
            fingerprint = (getattr(resolution, "evidence", None) or {}).get("fingerprint", "")

        entry = (key, fingerprint)
        self._history.append(entry)

        tail = self._history[-self.limit:]
        settled = len(tail) == self.limit and len(set(tail)) == 1

        if settled:
            if resolved:
                return self._decision(
                    STUCK, state, fingerprint,
                    f"{key} unchanged for {self.limit} observations",
                )
            return self._decision(
                STABLE_UNKNOWN, None, fingerprint,
                f"{key} with a settled page for {self.limit} observations",
            )

        # A cycle needs the same (state, fingerprint) pair to keep coming back
        # while other states appear in between. Repeats alone are just a page
        # that has not finished rendering.
        distinct_states = {item[0] for item in self._history}
        if self._history.count(entry) >= self.limit and len(distinct_states) > 1:
            return self._decision(
                CYCLE, state, fingerprint,
                f"{key} revisited {self._history.count(entry)} times across "
                f"{len(distinct_states)} states",
            )

        return self._decision(PROGRESSING, state, fingerprint, "page is still moving")

    # ------------------------------------------------------------------
    def _decision(self, status, state, fingerprint, detail):
        return ProgressDecision(
            status=status, state=state, fingerprint=fingerprint,
            history=self.history, detail=detail,
        )
