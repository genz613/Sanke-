"""
Recovery policies — one module per automation phase.

Each policy is a pure decision object: given a failure + context it returns a
``RecoveryAction``.  No Selenium, no DB, no sleeping — just the decision.

    BrowserPolicy   launch/crash/driver-dead handling  (batch_queue)
    LoginPolicy     block/verification/generic-fail classification  (login_checker)
    ComposePolicy   missing/stale elements, session abort threshold  (sender_worker)
    SendPolicy      daily-limit, missing-subject, limit-check cadence  (sender_worker)
    PopupPolicy     interstitial modal dismissal  (login + compose)
    TimeoutPolicy   per-operation wait budgets + on-timeout response
"""

from .browser_policy import BrowserPolicy
from .compose_policy import ComposePolicy
from .login_policy import LoginPolicy
from .popup_policy import PopupPolicy
from .send_policy import SendPolicy
from .timeout_policy import TimeoutPolicy

__all__ = [
    "BrowserPolicy",
    "ComposePolicy",
    "LoginPolicy",
    "PopupPolicy",
    "SendPolicy",
    "TimeoutPolicy",
]
