"""Escalation — navigation outcome to typed exception. Nothing further.

This is the seam between the state engine and ``mail_engine.recovery``. It
translates what the engine observed into the exception types that already
exist, and stops there::

    ACCOUNT_BLOCKED        -> AccountBlockedError
    BAD_CREDENTIALS        -> LoginFailedError
    OTP_CODE               -> NeedsVerificationError(kind="otp")
    HUMAN_CHALLENGE        -> NeedsVerificationError(kind="human")
    DAILY_LIMIT            -> DailyLimitReachedError
    STUCK / CYCLE          -> LoginFailedError
    STABLE_UNKNOWN         -> LoginFailedError

``RecoveryManager`` stays the only place that turns those into BLOCKED /
NEED_VERIFICATION / NOT_LOGINED / PENDING. Deliberately no status vocabulary
here: two competing policy systems is exactly the failure this avoids. The
rule table says a page reports a *condition* (``blocked`` / ``verification`` /
``limit``), never a sender status.

Note the ordering: a resolved terminal condition outranks a movement problem.
Being stuck on the blocked screen is still a blocked account, and calling it a
generic login failure would send the row back through retries it cannot pass.
"""

from mail_engine.locators.progress_guard import CYCLE, STABLE_UNKNOWN, STUCK
from mail_engine.locators.state_resolver import AMBIGUOUS, RESOLVED, UNKNOWN
from mail_engine.recovery.exceptions import (
    AccountBlockedError,
    DailyLimitReachedError,
    LoginFailedError,
    NeedsVerificationError,
)

# Condition reported by a terminal state -> the exception that carries it.
_CONDITION_ERRORS = {
    "blocked": AccountBlockedError,
    "limit": DailyLimitReachedError,
    # Rejected credentials are retryable, same as the legacy path's generic
    # failure — but recognised on sight instead of by stalling on the form.
    "credentials": LoginFailedError,
}

_MOVEMENT_FAILURES = {
    STUCK: "navigation stalled",
    CYCLE: "navigation looped",
    STABLE_UNKNOWN: "page did not resolve to a known state",
}


def escalate(resolution, progress=None, rules=None, trace=None):
    """Return the exception this outcome warrants, or None to keep navigating.

    Returning rather than raising keeps the decision with the caller, the same
    way ``ProgressGuard.record`` reports instead of raising.
    """
    detail_suffix = f" [{' -> '.join(trace.path())}]" if trace is not None and len(trace) else ""

    status = getattr(resolution, "status", None)
    state = getattr(resolution, "state", None)

    if status == RESOLVED and state:
        act = ((rules or {}).get(state) or {}).get("act") or {}
        if act.get("kind") == "terminal":
            condition = act.get("condition")
            if condition == "verification":
                kind = act.get("verification_kind", "")
                return NeedsVerificationError(
                    detail=f"{state}{detail_suffix}", kind=kind,
                )
            error_type = _CONDITION_ERRORS.get(condition)
            if error_type is not None:
                return error_type(detail=f"{state}{detail_suffix}")

    movement = getattr(progress, "status", None)
    if movement in _MOVEMENT_FAILURES:
        reason = _MOVEMENT_FAILURES[movement]
        where = state or status or "UNRESOLVED"
        detail = getattr(progress, "detail", "") or ""
        return LoginFailedError(
            detail=f"{reason} at {where}: {detail}{detail_suffix}".strip(),
        )

    if status in (UNKNOWN, AMBIGUOUS) and movement is None:
        # No movement history to consult yet — one unreadable snapshot is not
        # a failure, it is a reason to take another.
        return None

    return None
