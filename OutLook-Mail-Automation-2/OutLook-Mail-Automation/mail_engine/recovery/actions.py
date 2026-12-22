"""
Recovery actions — the vocabulary the policy layer returns.

A policy never *performs* anything (no Selenium, no DB writes).  It returns a
``RecoveryAction`` describing the decision; the existing automation modules
execute it.  This is the "centralised policy, distributed mechanism" split.

``MarkStatus`` mirrors ``mail_engine.sender.SenderStatus`` by value so the
executor can map an action's ``mark_status`` straight onto a sender row without
this subsystem importing the sender/DB layer.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class MarkStatus(str, Enum):
    """Sender-row statuses a recovery decision may request (mirrors SenderStatus)."""

    USED = "USED"
    BLOCKED = "BLOCKED"
    LOGGED_IN = "LOGGED_IN"
    PENDING = "PENDING"
    FAILED = "FAILED"
    NOT_LOGINED = "NOT_LOGINED"
    NEED_VERIFICATION = "NEED_VERIFICATION"
    # Limit-reached is stored as "L(<recipients>)"; see MarkStatus.limit.

    @staticmethod
    def limit(count: int) -> str:
        """The 'limit reached' status shape, e.g. ``L(12)``.

        ``count`` is whatever the caller passes, so this is the *shape* of the
        status, not the value written to a sender row. The executor writes the
        row through ``SenderManager.mark_sender_limit_reached``, which converts
        messages into recipients by multiplying by the day's max BCC size — the
        same unit as the success marker. Do not write this string to a row
        directly, or the column would mix messages and recipients.
        """
        return f"L({int(count)})"


class ActionKind(Enum):
    """What the executor should do in response to a failure."""

    RETRY = "retry"                       # try the same operation again
    RELAUNCH_BROWSER = "relaunch_browser"  # restart the browser, then continue
    DISMISS_POPUP = "dismiss_popup"        # close an interstitial and continue
    REFILL_AND_RESEND = "refill_and_resend"  # e.g. missing-subject recovery
    SKIP = "skip"                          # give up on this unit, move on
    DEFER_RETRY = "defer_retry"            # queue for a later retry pass
    ABORT_SENDER = "abort_sender"          # stop this sender's session
    ABORT_FOLDER = "abort_folder"          # stop the whole folder
    STOP_LIMIT_REACHED = "stop_limit_reached"  # daily limit — stop + mark L(n)
    CONTINUE = "continue"                  # tolerate; proceed to next unit
    FAIL = "fail"                          # unrecoverable


@dataclass(frozen=True)
class RecoveryAction:
    """An immutable recovery decision.

    Attributes
    ----------
    kind            : what to do (:class:`ActionKind`)
    reason          : human-readable explanation (for logs/telemetry)
    backoff_seconds : how long to wait before acting (0 = immediately)
    mark_status     : sender status to stamp, or None
    retries_remaining : remaining attempts when kind == RETRY, else None
    popup           : popup key when kind == DISMISS_POPUP
    """

    kind: ActionKind
    reason: str = ""
    backoff_seconds: float = 0.0
    mark_status: str | None = None
    retries_remaining: int | None = None
    popup: str | None = None

    # -- ergonomic predicates -------------------------------------------------
    @property
    def should_retry(self) -> bool:
        return self.kind in (ActionKind.RETRY, ActionKind.RELAUNCH_BROWSER,
                             ActionKind.REFILL_AND_RESEND)

    @property
    def is_terminal(self) -> bool:
        """True when the unit (sender/folder) should stop after this action."""
        return self.kind in (
            ActionKind.ABORT_SENDER,
            ActionKind.ABORT_FOLDER,
            ActionKind.STOP_LIMIT_REACHED,
            ActionKind.FAIL,
        )

    # -- factory helpers (keep call sites terse & consistent) -----------------
    @classmethod
    def retry(cls, remaining: int, reason: str = "", backoff: float = 0.0) -> "RecoveryAction":
        return cls(ActionKind.RETRY, reason, backoff, retries_remaining=remaining)

    @classmethod
    def relaunch(cls, reason: str = "", mark_status: str | None = None,
                 backoff: float = 0.0) -> "RecoveryAction":
        return cls(ActionKind.RELAUNCH_BROWSER, reason, backoff, mark_status=mark_status)

    @classmethod
    def dismiss(cls, popup: str, reason: str = "") -> "RecoveryAction":
        return cls(ActionKind.DISMISS_POPUP, reason or f"dismiss {popup}", popup=popup)

    @classmethod
    def abort_sender(cls, reason: str = "", mark_status: str | None = None) -> "RecoveryAction":
        return cls(ActionKind.ABORT_SENDER, reason, mark_status=mark_status)

    @classmethod
    def skip(cls, reason: str = "", mark_status: str | None = None) -> "RecoveryAction":
        return cls(ActionKind.SKIP, reason, mark_status=mark_status)

    @classmethod
    def defer(cls, reason: str = "", mark_status: str | None = None) -> "RecoveryAction":
        return cls(ActionKind.DEFER_RETRY, reason, mark_status=mark_status)

    @classmethod
    def cont(cls, reason: str = "") -> "RecoveryAction":
        return cls(ActionKind.CONTINUE, reason)

    @classmethod
    def fail(cls, reason: str = "", mark_status: str | None = None) -> "RecoveryAction":
        return cls(ActionKind.FAIL, reason, mark_status=mark_status)
