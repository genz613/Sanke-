"""
RecoveryManager — the single authority on *what recovery to perform*.

Callers hand it a failure (an ``AutomationError``) plus a small ``RecoveryContext``
and get back a ``RecoveryAction``.  They then *execute* that action using their
existing mechanism (relaunch the browser, click Cancel, mark a row, …).  They
never decide the policy themselves — that is the whole point of centralising it.

Routing is by exception type; each branch delegates to the matching policy.  The
``RetryManager`` is shared with ``ComposePolicy`` so all attempt-limit decisions
come from one configured source.
"""

from __future__ import annotations

from dataclasses import dataclass

from .actions import RecoveryAction
from .exceptions import (
    AutomationError,
    BrowserCrashError,
    BrowserLaunchError,
    ComposeError,
    DailyLimitReachedError,
    DriverDeadError,
    ElementNotFoundError,
    LoginError,
    MissingSubjectError,
    OperationTimeoutError,
    StaleElementError,
    UnexpectedPopupError,
)
from .policies import (
    BrowserPolicy,
    ComposePolicy,
    LoginPolicy,
    PopupPolicy,
    SendPolicy,
    TimeoutPolicy,
)
from .retry_manager import RetryManager


@dataclass
class RecoveryContext:
    """Phase-specific facts a policy may need to decide.

    All optional — each policy reads only the fields relevant to its failure.
    """

    is_retry: bool = False              # are we in a retry pass? (browser marking)
    current_status: str | None = None   # sender's existing status (preservation)
    attempt: int = 1                     # 1-based attempt number (find retries)
    recipient_field: bool = False        # element failure was a recipient field
    consecutive_failures: int = 0        # sender-session failure counter
    sent_count: int = 0                  # emails already sent this session
    operation: str = ""                  # operation key (element/timeout context)


class RecoveryManager:
    """Routes a failure to the owning policy and returns a RecoveryAction."""

    def __init__(
        self,
        retry_manager: RetryManager | None = None,
        browser_policy: BrowserPolicy | None = None,
        login_policy: LoginPolicy | None = None,
        compose_policy: ComposePolicy | None = None,
        send_policy: SendPolicy | None = None,
        popup_policy: PopupPolicy | None = None,
        timeout_policy: TimeoutPolicy | None = None,
    ) -> None:
        self.retry = retry_manager or RetryManager()
        self.browser = browser_policy or BrowserPolicy()
        self.login = login_policy or LoginPolicy()
        self.compose = compose_policy or ComposePolicy(self.retry)
        self.send = send_policy or SendPolicy()
        self.popup = popup_policy or PopupPolicy()
        self.timeout = timeout_policy or TimeoutPolicy()

    # ------------------------------------------------------------------
    def resolve(self, error: AutomationError, context: RecoveryContext | None = None) -> RecoveryAction:
        """Return the recovery action for *error*."""
        ctx = context or RecoveryContext()

        # --- browser / driver -------------------------------------------------
        if isinstance(error, BrowserLaunchError):
            return self.browser.on_launch_failure(ctx.is_retry, ctx.current_status)
        if isinstance(error, BrowserCrashError):
            return self.browser.on_crash(ctx.is_retry, ctx.current_status)
        if isinstance(error, DriverDeadError):
            return self.browser.on_driver_dead()

        # --- login ------------------------------------------------------------
        if isinstance(error, LoginError):
            return self.login.classify(error)

        # --- send -------------------------------------------------------------
        if isinstance(error, DailyLimitReachedError):
            return self.send.on_daily_limit(ctx.sent_count)
        if isinstance(error, MissingSubjectError):
            return self.send.on_missing_subject()

        # --- compose ----------------------------------------------------------
        if isinstance(error, UnexpectedPopupError):
            return self.popup.resolve(error.popup)
        if isinstance(error, (ElementNotFoundError, StaleElementError)):
            return self.compose.on_element_missing(
                ctx.operation or "element", ctx.attempt, recipient=ctx.recipient_field
            )
        if isinstance(error, ComposeError):
            # Any other compose failure: tolerate as one failure.
            return RecoveryAction.cont(reason="compose failure tolerated")

        # --- timeouts ---------------------------------------------------------
        if isinstance(error, OperationTimeoutError):
            return self.timeout.on_timeout(error.operation or ctx.operation)

        # --- anything else ----------------------------------------------------
        return RecoveryAction.fail(reason=f"unhandled error: {type(error).__name__}")

    # ------------------------------------------------------------------
    def on_session_failure(self, consecutive_failures: int, sent_count: int) -> RecoveryAction:
        """Convenience passthrough for the sender-session abort decision."""
        return self.compose.on_session_failure(consecutive_failures, sent_count)
