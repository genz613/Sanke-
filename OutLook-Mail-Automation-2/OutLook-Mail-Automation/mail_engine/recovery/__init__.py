"""
mail_engine.recovery — centralised retry + recovery policy.

────────────────────────────────────────────────────────────────────────────
STATUS: decision core FROZEN at v1.0 (managers, policies, actions, exceptions).
No new features / no behavioural changes there — bug fixes, policy tuning, and
tests only.  The additive OBSERVABILITY layer (events) may still grow;
RecoveryEvent records executed decisions; unused aggregate metrics were retired.
────────────────────────────────────────────────────────────────────────────

    RecoveryManager   decides *what* recovery action a failure warrants.  [frozen]
    RetryManager      decides *whether/when/how often* to retry.           [frozen]
    policies/*        one decision object per automation phase.            [frozen]
    RecoveryAction    the returned decision (executed by existing modules).[frozen]
    exceptions        the failure taxonomy policies match on.              [frozen]
    RecoveryEvent     the audit record of an executed decision.       [observability]

Principle: **centralised policy, distributed mechanism.**  These managers make
the *decisions*; ``MailSender``, ``MultiBrowserWorker`` and
``OutlookHandler`` keep *executing* them (Selenium, browser launch, DB writes).

Status: new subsystem (Phase 1). It encodes today's behaviour exactly; the live
modules are migrated onto it once coverage/soak confirm parity.  Nothing here
imports Selenium, the DB, or the sender layer.
"""

from .actions import ActionKind, MarkStatus, RecoveryAction
from .events import RecoveryEvent
from .exceptions import (
    AccountBlockedError,
    AutomationError,
    BrowserCrashError,
    BrowserError,
    BrowserLaunchError,
    ComposeError,
    DailyLimitReachedError,
    DriverDeadError,
    ElementNotFoundError,
    LoginConnectionError,
    LoginError,
    LoginFailedError,
    MissingSubjectError,
    NeedsVerificationError,
    OperationTimeoutError,
    SendError,
    StaleElementError,
    UnexpectedPopupError,
)
from .recovery_manager import RecoveryContext, RecoveryManager
from .retry_manager import RetryDecision, RetryManager, RetryPolicy

__version__ = "1.2.0"  # decision core frozen at 1.0; 1.2 = event-only observability

__all__ = [
    "RecoveryManager",
    "RecoveryContext",
    "RetryManager",
    "RetryPolicy",
    "RetryDecision",
    "RecoveryAction",
    "RecoveryEvent",
    "ActionKind",
    "MarkStatus",
    # exceptions
    "AutomationError",
    "BrowserError",
    "BrowserLaunchError",
    "BrowserCrashError",
    "DriverDeadError",
    "LoginError",
    "AccountBlockedError",
    "NeedsVerificationError",
    "LoginConnectionError",
    "LoginFailedError",
    "ComposeError",
    "ElementNotFoundError",
    "StaleElementError",
    "UnexpectedPopupError",
    "SendError",
    "DailyLimitReachedError",
    "MissingSubjectError",
    "OperationTimeoutError",
]
