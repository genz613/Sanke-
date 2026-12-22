"""
LoginPolicy — classifies login failures into a recovery decision.

Faithful to ``OutlookHandler._perform_login`` + ``Login`` today:

    account_blocked      → MARK_BLOCKED            (terminal)
    needs_verification   → MARK_NEED_VERIFICATION  (terminal)
    connection error     → DEFER_RETRY / NOT_LOGINED (one deferred pass)
    generic login fail   → DEFER_RETRY / NOT_LOGINED (one deferred pass)
    exception in process → MARK_PENDING            (main retry loop picks it up)

The 'use your password' in-login retry cap (5) lives in the RetryManager as the
``login_password`` policy; ``password_retry`` exposes it here for convenience.
"""

from __future__ import annotations

from ..actions import ActionKind, MarkStatus, RecoveryAction
from ..exceptions import (
    AccountBlockedError,
    LoginConnectionError,
    LoginError,
    LoginFailedError,
    NeedsVerificationError,
)


class LoginPolicy:
    def classify(self, error: LoginError) -> RecoveryAction:
        """Map a login error to its recovery action."""
        if isinstance(error, AccountBlockedError):
            return RecoveryAction(
                ActionKind.FAIL, reason="account blocked",
                mark_status=MarkStatus.BLOCKED.value,
            )
        if isinstance(error, NeedsVerificationError):
            return RecoveryAction(
                ActionKind.FAIL, reason="human verification required",
                mark_status=MarkStatus.NEED_VERIFICATION.value,
            )
        if isinstance(error, (LoginConnectionError, LoginFailedError)):
            # Both are queued for the single deferred retry pass as NOT_LOGINED.
            return RecoveryAction.defer(
                reason="login failed — deferred retry",
                mark_status=MarkStatus.NOT_LOGINED.value,
            )
        # Unknown/unexpected login exception → PENDING (main retry loop).
        return RecoveryAction(
            ActionKind.DEFER_RETRY, reason="unexpected login exception",
            mark_status=MarkStatus.PENDING.value,
        )

    def on_process_exception(self) -> RecoveryAction:
        """An exception escaped the login/send pipeline → mark PENDING."""
        return RecoveryAction(
            ActionKind.DEFER_RETRY, reason="exception in process logic",
            mark_status=MarkStatus.PENDING.value,
        )
