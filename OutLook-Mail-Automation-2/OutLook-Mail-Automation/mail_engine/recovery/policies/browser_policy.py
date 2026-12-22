"""
BrowserPolicy — decisions for browser/driver failures.

Faithful to ``MultiBrowserWorker.run`` today:

    * launch failure   → SKIP the row (mark FAILED only on a retry pass).
    * crash mid-session→ RELAUNCH the browser (mark FAILED only on a retry pass).
    * driver dead      → ABORT this sender's session (send_process returns early).

``_mark_retry_failed``'s status-preservation rule is reproduced in
``preserves_status``: a row already carrying a meaningful terminal status
(BLOCKED, limit ``L(..)``, retry ``R(..)``, or a numeric sent-count) is NOT
overwritten with FAILED.
"""

from __future__ import annotations

from ..actions import MarkStatus, RecoveryAction


class BrowserPolicy:
    @staticmethod
    def preserves_status(current_status: str | None) -> bool:
        """True when *current_status* must be preserved instead of marking FAILED."""
        if not current_status:
            return False
        s = current_status.strip()
        return (
            s == MarkStatus.BLOCKED.value
            or s.startswith("L(")
            or s.startswith("R(")
            or s.isdigit()
        )

    def on_launch_failure(self, is_retry: bool, current_status: str | None = None) -> RecoveryAction:
        """Browser failed to launch for this account."""
        mark = self._retry_failure_status(is_retry, current_status)
        return RecoveryAction.skip(reason="browser launch failed", mark_status=mark)

    def on_crash(self, is_retry: bool, current_status: str | None = None) -> RecoveryAction:
        """Browser crashed while processing the account."""
        mark = self._retry_failure_status(is_retry, current_status)
        return RecoveryAction.relaunch(reason="browser crashed mid-session", mark_status=mark)

    def on_driver_dead(self) -> RecoveryAction:
        """Driver stopped responding — end the sender session cleanly."""
        return RecoveryAction.abort_sender(reason="driver died mid-session")

    # ------------------------------------------------------------------
    def _retry_failure_status(self, is_retry: bool, current_status: str | None) -> str | None:
        """FAILED only on a retry pass, and only when not preserving status."""
        if not is_retry:
            return None
        if self.preserves_status(current_status):
            return None
        return MarkStatus.FAILED.value
