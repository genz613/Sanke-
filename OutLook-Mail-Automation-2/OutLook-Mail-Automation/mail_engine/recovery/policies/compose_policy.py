"""
ComposePolicy — decisions inside the compose window.

Faithful to ``MailSender`` today:

    * missing/stale element → RETRY via the RetryManager's ``find_element``
      (or ``find_recipient``) policy; when attempts are exhausted, the field is
      considered fatal for the current email → CONTINUE to the next batch
      (send_process treats a failed compose as one failure, not a hard stop).
    * session failure count → the consecutive-failure counter aborts the sender
      at 3 (``sender_session`` policy); below that, CONTINUE with the next batch.
"""

from __future__ import annotations

from ..actions import RecoveryAction
from ..retry_manager import RetryManager


class ComposePolicy:
    def __init__(self, retry_manager: RetryManager | None = None) -> None:
        self._retry = retry_manager or RetryManager()

    def on_element_missing(self, operation: str, attempt: int, *, recipient: bool = False) -> RecoveryAction:
        """A compose element wasn't found on *attempt* (1-based)."""
        policy = "find_recipient" if recipient else "find_element"
        decision = self._retry.decide(policy, attempt)
        if decision.should_retry:
            return RecoveryAction.retry(
                remaining=decision.remaining,
                reason=f"{operation}: element missing, retrying",
                backoff=decision.delay_seconds,
            )
        # Exhausted: this email can't be composed → treat as one failure and move on.
        return RecoveryAction.cont(reason=f"{operation}: element not found after retries")

    def on_session_failure(self, consecutive_failures: int, sent_count: int) -> RecoveryAction:
        """Decide whether the sender's session should abort after a failure.

        Mirrors send_process exactly: abort when ``consecutive_failures >= 3``
        (the ``sender_session`` policy's ``max_attempts`` is the threshold).
        This is a strike-count threshold, not a retry-attempt decision, so we
        compare against the threshold directly rather than via ``decide()``.
        """
        threshold = self._retry.policy("sender_session").max_attempts  # 3
        if consecutive_failures >= threshold:
            # Partial success → stamp the plain count so it isn't lost. On a
            # 0-sent abort the live code stamps nothing (the caller marks
            # PENDING), so mark_status stays None here to match exactly.
            mark = str(sent_count) if sent_count > 0 else None
            return RecoveryAction.abort_sender(
                reason="max consecutive failures reached", mark_status=mark,
            )
        return RecoveryAction.cont(reason="failure tolerated — retry next batch")
