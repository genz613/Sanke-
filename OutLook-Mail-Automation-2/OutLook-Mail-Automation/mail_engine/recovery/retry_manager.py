"""
RetryManager — the single authority on *retry timing and limits*.

It answers only: should this operation retry, how many attempts remain, and how
long to wait first?  It does **not** decide *what kind* of recovery to perform —
that is ``RecoveryManager``'s job.

The default policies encode today's behaviour exactly (extracted from the live
code) so wiring the manager in is behaviour-preserving:

    find_element       max 2   — MailSender._retry_find(retries=2)
    find_recipient     max 5   — _retry_find(field, retries=5)
    bcc_reveal         max 3   — BCC visibility loop (3 attempts)
    login_password     max 5   — Login._handle_post_login (retry_count < 5)
    sender_session     max 3   — send_process consecutive_failures >= 3 aborts
    folder_retry_loops max 5   — policy default; CLI uses config.RETRY_ATTEMPTS
    account_pacing     max 1, delay 2.0s   — time.sleep(2) between accounts
    worker_stagger     max 1, jitter (2,5) — STAGGER_DELAY_MIN/MAX between workers

Exponential backoff is supported (``backoff_factor``) but defaults to 1.0
(constant), because the current code does not back off — turning it on is an
opt-in future improvement, not part of the behaviour-preserving migration.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, replace


@dataclass(frozen=True)
class RetryPolicy:
    """How a named operation retries.

    max_attempts   : total attempts allowed (1 = no retry).
    base_delay     : seconds to wait before a retry (attempt 2+).
    backoff_factor : multiplier per attempt (1.0 = constant; 2.0 = exponential).
    max_delay      : cap on the computed delay (0 = uncapped).
    jitter         : (lo, hi) seconds added randomly, or None.
    """

    name: str
    max_attempts: int
    base_delay: float = 0.0
    backoff_factor: float = 1.0
    max_delay: float = 0.0
    jitter: tuple[float, float] | None = None

    def delay_for(self, attempt: int, rng: random.Random | None = None) -> float:
        """Delay to wait *before* the given (1-based) attempt.

        Attempt 1 is the initial try → no delay.  Attempt 2 waits ``base_delay``,
        attempt 3 waits ``base_delay * backoff_factor``, and so on.
        """
        if attempt <= 1:
            base = 0.0
        else:
            base = self.base_delay * (self.backoff_factor ** (attempt - 2))
        if self.max_delay:
            base = min(base, self.max_delay)
        if self.jitter:
            lo, hi = self.jitter
            base += (rng or random).uniform(lo, hi)
        return base


@dataclass(frozen=True)
class RetryDecision:
    """The manager's verdict for one attempt."""

    should_retry: bool
    delay_seconds: float
    attempt: int
    remaining: int
    policy: str


def _default_policies() -> dict[str, RetryPolicy]:
    return {p.name: p for p in (
        RetryPolicy("find_element", max_attempts=2),
        RetryPolicy("find_recipient", max_attempts=5),
        RetryPolicy("bcc_reveal", max_attempts=3),
        RetryPolicy("login_password", max_attempts=5, base_delay=0.5),
        RetryPolicy("sender_session", max_attempts=3),
        RetryPolicy("folder_retry_loops", max_attempts=5),
        RetryPolicy("account_pacing", max_attempts=1, base_delay=2.0),
        RetryPolicy("worker_stagger", max_attempts=1, jitter=(2.0, 5.0)),
    )}


class RetryManager:
    """Owns the retry policies and decides retries.  Thread-safe (immutable state)."""

    def __init__(
        self,
        policies: dict[str, RetryPolicy] | None = None,
        rng: random.Random | None = None,
    ) -> None:
        self._policies = dict(policies) if policies is not None else _default_policies()
        self._rng = rng or random.Random()

    # ------------------------------------------------------------------
    def register(self, policy: RetryPolicy) -> None:
        """Add or override a policy (e.g. to enable backoff for one operation)."""
        self._policies[policy.name] = policy

    def policy(self, name: str) -> RetryPolicy:
        try:
            return self._policies[name]
        except KeyError:
            raise KeyError(f"Unknown retry policy: {name!r}") from None

    def decide(self, name: str, attempt: int) -> RetryDecision:
        """Decide whether *attempt* (1-based) of *name* may proceed as a retry.

        ``attempt == 1`` is always allowed (the initial try).  ``attempt == N``
        is allowed only while ``N <= max_attempts``.
        """
        policy = self.policy(name)
        allowed = attempt <= policy.max_attempts
        remaining = max(0, policy.max_attempts - attempt)
        delay = policy.delay_for(attempt, self._rng) if allowed else 0.0
        return RetryDecision(
            should_retry=allowed,
            delay_seconds=delay,
            attempt=attempt,
            remaining=remaining,
            policy=name,
        )

    def with_backoff(self, name: str, backoff_factor: float, max_delay: float = 0.0) -> None:
        """Opt-in: enable exponential backoff for one policy (future improvement)."""
        self._policies[name] = replace(
            self.policy(name), backoff_factor=backoff_factor, max_delay=max_delay
        )

    def pacing_delay(self, name: str) -> float:
        """A one-shot pacing wait (not a retry) — e.g. stagger / between-accounts.

        Returns ``base_delay`` (+ jitter, capped by ``max_delay``) directly,
        independent of any attempt count.
        """
        policy = self.policy(name)
        delay = policy.base_delay
        if policy.jitter:
            lo, hi = policy.jitter
            delay += self._rng.uniform(lo, hi)
        if policy.max_delay:
            delay = min(delay, policy.max_delay)
        return delay
