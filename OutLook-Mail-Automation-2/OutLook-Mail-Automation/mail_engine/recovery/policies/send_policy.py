"""
SendPolicy — decisions at send time.

Faithful to ``MailSender`` today:

    daily limit reached  → STOP_LIMIT_REACHED, mark ``L(<sent_count>)`` (terminal
                           for the sender; recipients of the failed email are
                           released, not marked USED).
    missing subject      → REFILL_AND_RESEND (click 'Don't send', refill, resend).
    limit-check cadence  → should_check_limit(i): check on the 1st/2nd/3rd email
                           and then every 5th — ``(i % 5 == 1) or (i <= 3)``.
"""

from __future__ import annotations

from ..actions import ActionKind, MarkStatus, RecoveryAction


class SendPolicy:
    def on_daily_limit(self, sent_count: int) -> RecoveryAction:
        """Daily send limit reached → stop this sender, record L(count)."""
        return RecoveryAction(
            ActionKind.STOP_LIMIT_REACHED,
            reason="daily limit reached",
            mark_status=MarkStatus.limit(sent_count),
        )

    def on_missing_subject(self) -> RecoveryAction:
        """Outlook's missing-subject reminder → refill the subject and resend."""
        return RecoveryAction(
            ActionKind.REFILL_AND_RESEND, reason="missing subject — refill & resend",
        )

    @staticmethod
    def should_check_limit(index: int) -> bool:
        """Whether to run the daily-limit check on email number *index* (1-based).

        Matches ``check_limit = (i % 5 == 1) or (i <= 3)``.
        """
        return (index % 5 == 1) or (index <= 3)
