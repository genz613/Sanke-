"""
RecoveryEvent — the audit record of an *executed* recovery.

Distinct from ``RecoveryAction``:

    RecoveryAction   the DECISION  ("relaunch the browser")   — made by a policy
          │
          ▼  executor performs it
    RecoveryEvent    the AUDIT RECORD ("relaunched, ok, 412ms") — emitted after

A policy cannot produce an event because it does not execute anything and so
cannot know ``success`` or ``elapsed_ms``.  The event is therefore built by the
*executor* (the integration layer) once the action has run.  Kept as a plain,
immutable value so it can be logged today and streamed to telemetry / a
dashboard later without changing anything here.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from .actions import RecoveryAction


@dataclass(frozen=True)
class RecoveryEvent:
    """Immutable record of one executed recovery decision."""

    action: str                       # ActionKind value that was executed
    policy: str = ""                  # policy / retry-policy that produced it
    attempt: int = 1                  # 1-based attempt this recovery applied to
    success: bool = False             # did the executed action succeed?
    reason: str = ""                  # decision reason (carried from the action)
    elapsed_ms: float = 0.0           # wall time to execute the recovery
    browser_id: int | None = None
    folder: str | None = None
    sender: str | None = None
    timestamp: float = field(default_factory=time.time)

    @classmethod
    def from_action(
        cls,
        action: RecoveryAction,
        *,
        success: bool,
        policy: str = "",
        attempt: int = 1,
        elapsed_ms: float = 0.0,
        browser_id: int | None = None,
        folder: str | None = None,
        sender: str | None = None,
    ) -> "RecoveryEvent":
        """Build an event from the action that was executed plus the outcome."""
        return cls(
            action=action.kind.value,
            policy=policy,
            attempt=attempt,
            success=success,
            reason=action.reason,
            elapsed_ms=round(elapsed_ms, 2),
            browser_id=browser_id,
            folder=folder,
            sender=sender,
        )

    def to_log_line(self) -> str:
        outcome = "ok" if self.success else "FAILED"
        who = self.sender or "-"
        return (
            f"[recovery] {self.action} ({self.policy or 'n/a'}) "
            f"attempt={self.attempt} → {outcome} | "
            f"browser={self.browser_id if self.browser_id is not None else '-'} "
            f"folder={self.folder or '-'} sender={who} "
            f"elapsed={self.elapsed_ms}ms | {self.reason}"
        )
