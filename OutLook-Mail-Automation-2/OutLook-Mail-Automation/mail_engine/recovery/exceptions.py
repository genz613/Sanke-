"""
Failure taxonomy for the recovery subsystem.

These exception types name the failure modes the automation actually hits today
(scattered across ``login_checker``, ``sender_worker``, ``campaign_manager`` and
``batch_queue``).  Centralising them lets ``RecoveryManager`` decide *what to do*
by matching on a type rather than on ad-hoc string checks.

The classes are pure data carriers — raising/handling them is the executor's job;
deciding the response is the policy layer's job.
"""

from __future__ import annotations


class AutomationError(Exception):
    """Base for every recoverable automation failure.

    ``detail`` is a free-text description; ``cause`` optionally wraps the
    original exception for logging/telemetry.
    """

    def __init__(self, detail: str = "", cause: BaseException | None = None) -> None:
        super().__init__(detail or self.__class__.__name__)
        self.detail = detail
        self.cause = cause


# ---------------------------------------------------------------------------
# Browser / driver layer  (batch_queue.MultiBrowserWorker)
# ---------------------------------------------------------------------------
class BrowserError(AutomationError):
    """Base for browser/driver problems."""


class BrowserLaunchError(BrowserError):
    """The browser/driver could not be launched for an account."""


class BrowserCrashError(BrowserError):
    """The browser/driver crashed mid-session (exception during processing)."""


class DriverDeadError(BrowserError):
    """The driver stopped responding (``_is_driver_alive`` went False)."""


# ---------------------------------------------------------------------------
# Login layer  (login_checker.Login, campaign_manager.OutlookHandler)
# ---------------------------------------------------------------------------
class LoginError(AutomationError):
    """Base for login failures."""


class AccountBlockedError(LoginError):
    """Explicit Microsoft block screen detected."""


class NeedsVerificationError(LoginError):
    """Microsoft is asking the account owner to prove something.

    ``kind`` is a stable key naming which challenge appeared:

        ``"human"``  CAPTCHA / abuse gate — terminal, never auto-solved
        ``"otp"``    a verification-code prompt

    Both map to NEED_VERIFICATION today; the key is carried so a policy can
    treat them differently without re-detecting the screen. Matching stays on
    the type, so ``LoginPolicy.classify`` is unaffected.
    """

    def __init__(self, detail: str = "", cause: BaseException | None = None,
                 kind: str = "") -> None:
        super().__init__(detail or kind, cause)
        self.kind = kind


class LoginConnectionError(LoginError):
    """Proxy / connectivity failure while loading the login page."""


class LoginFailedError(LoginError):
    """Generic login failure (no block, no verification) — eligible for retry."""


# ---------------------------------------------------------------------------
# Compose layer  (sender_worker.MailSender._compose_and_send)
# ---------------------------------------------------------------------------
class ComposeError(AutomationError):
    """Base for compose-window failures."""


class ElementNotFoundError(ComposeError):
    """A required compose field/button was not found after retries."""


class StaleElementError(ComposeError):
    """A previously-found element went stale and must be re-located."""


class UnexpectedPopupError(ComposeError):
    """An interstitial modal interrupted the compose flow.

    ``popup`` is a stable key (e.g. ``"ADD_RECIPIENTS"``) the popup policy maps
    to a dismissal action.
    """

    def __init__(self, popup: str = "", detail: str = "", cause=None) -> None:
        super().__init__(detail or popup, cause)
        self.popup = popup


# ---------------------------------------------------------------------------
# Send layer  (sender_worker.MailSender)
# ---------------------------------------------------------------------------
class SendError(AutomationError):
    """Base for send-time failures."""


class DailyLimitReachedError(SendError):
    """Outlook reported the daily send limit was reached."""


class MissingSubjectError(SendError):
    """Outlook raised the 'missing subject' reminder."""


# ---------------------------------------------------------------------------
# Cross-cutting
# ---------------------------------------------------------------------------
class OperationTimeoutError(AutomationError):
    """A bounded wait elapsed.

    ``operation`` is a stable key (e.g. ``"post_login"``) the timeout policy uses
    to decide the response.
    """

    def __init__(self, operation: str = "", detail: str = "", cause=None) -> None:
        super().__init__(detail or operation, cause)
        self.operation = operation
