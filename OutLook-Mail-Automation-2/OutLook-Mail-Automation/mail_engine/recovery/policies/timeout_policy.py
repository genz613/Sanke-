"""
TimeoutPolicy — per-operation wait budgets and the on-timeout response.

The budgets are the ones the live code already uses (WebDriverWait timeouts and
the post-login poll), centralised so they can be tuned in one place and so the
recovery layer knows what to do when a wait elapses.

    post_login         120.0  — Login._handle_post_login poll window
    compose_dialog_close 8.0  — wait for compose dialog to vanish after Send
    send_button         10.0  — wait for the Send button
    subject_field        5.0  — wait for compose dialog to render
    loading_screen       5.0  — wait for the loading overlay to clear
    recipient_field      2.0  — per-attempt recipient field wait
    find_default         0.5  — default element find timeout

on_timeout maps an operation to a response: the post-login timeout defers the
sender (NOT_LOGINED, one retry pass); everything inside compose is tolerated as
a single failure (CONTINUE) so send_process's own counters govern the abort.
"""

from __future__ import annotations

from ..actions import MarkStatus, RecoveryAction

_TIMEOUTS = {
    "post_login": 120.0,
    "compose_dialog_close": 8.0,
    "send_button": 10.0,
    "subject_field": 5.0,
    "loading_screen": 5.0,
    "recipient_field": 2.0,
    "find_default": 0.5,
}

_DEFAULT_TIMEOUT = 5.0


class TimeoutPolicy:
    def timeout_for(self, operation: str) -> float:
        """Seconds to wait for *operation* (a sane default for unknown keys)."""
        return _TIMEOUTS.get(operation, _DEFAULT_TIMEOUT)

    def on_timeout(self, operation: str) -> RecoveryAction:
        """What to do when *operation*'s wait elapses."""
        if operation == "post_login":
            return RecoveryAction.defer(
                reason="post-login timeout", mark_status=MarkStatus.NOT_LOGINED.value,
            )
        # Compose-level timeouts are tolerated; the sender's failure counter decides.
        return RecoveryAction.cont(reason=f"{operation} timed out — tolerated")
