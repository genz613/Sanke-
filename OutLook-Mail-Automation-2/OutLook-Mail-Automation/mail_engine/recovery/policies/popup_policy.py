"""
PopupPolicy — how to dismiss interstitial modals.

The automation encounters a fixed set of interstitials during login and compose
(scattered ``safe_click_any``/ESC handling today).  This policy names them and
prescribes a dismissal method so the executor has one lookup instead of bespoke
handling at each call site.

``method`` is advisory — one of ``"click"`` (click a known close/cancel control),
``"escape"`` (send ESC), or ``"click_or_escape"`` (try click, fall back to ESC) —
matching what the current code does for each modal.  Unknown popups fall back to
ESC, which is the safest generic dismissal.
"""

from __future__ import annotations

from ..actions import RecoveryAction

# Known interstitials → dismissal method (derived from login_checker + sender_worker).
_KNOWN_POPUPS = {
    "ADD_RECIPIENTS": "click_or_escape",     # Cancel button, else ESC
    "DOWNLOAD_APP": "click_or_escape",       # Close button, else ESC
    "ATTACHMENT_REMINDER": "click",          # click Send
    "MISSING_SUBJECT": "click",              # click "Don't send"
    "PASSKEY": "click",                      # Back / "Sign in another way"
    "SECURITY_INFO_PENDING": "click",        # JS-clicked Next
    "CONTINUE_TO_SIGN_IN": "click",          # click "Continue to sign in"
}

_FALLBACK_METHOD = "escape"


class PopupPolicy:
    def is_known(self, popup: str) -> bool:
        return popup in _KNOWN_POPUPS

    def dismissal_method(self, popup: str) -> str:
        """Return the dismissal method for *popup* (ESC for anything unknown)."""
        return _KNOWN_POPUPS.get(popup, _FALLBACK_METHOD)

    def resolve(self, popup: str) -> RecoveryAction:
        """Return a DISMISS_POPUP action carrying the popup key + method."""
        method = self.dismissal_method(popup)
        return RecoveryAction.dismiss(popup, reason=f"dismiss {popup} via {method}")
