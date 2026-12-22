"""LoginResult — what a login attempt meant, whichever engine produced it.

This is the boundary object for the rollout. Callers above ``Login`` may know::

    SUCCESS / BLOCKED / NEED_VERIFICATION / RETRYABLE_FAILURE

and must not know ``Resolution``, ``ProgressDecision``, snapshots, fingerprints
or resolver precedence. Those are navigator internals; leaking them here would
make every consumer depend on the engine that happened to run.

``engine`` is provenance for telemetry only — never for policy. Branching on it
outside the login layer would rebuild the coupling this object exists to avoid.
"""

from dataclasses import dataclass

SUCCESS = "SUCCESS"
BLOCKED = "BLOCKED"
NEED_VERIFICATION = "NEED_VERIFICATION"
RETRYABLE_FAILURE = "RETRYABLE_FAILURE"

LEGACY = "legacy"
STATE = "state"


@dataclass(frozen=True)
class LoginResult:
    """One attempt's outcome, normalised across engines."""

    success: bool = False
    blocked: bool = False
    needs_verification: bool = False
    verification_kind: str = ""
    error: Exception | None = None
    engine: str = LEGACY
    # Seconds from the attempt starting to the outcome being recognised. The
    # comparison metric that shows the new engine reaching the same answer
    # sooner, rather than merely reaching the same answer.
    duration_seconds: float = 0.0
    # Where it ended, as a name. Free text for logs; never parsed for policy.
    detail: str = ""

    @property
    def outcome(self):
        if self.success:
            return SUCCESS
        if self.blocked:
            return BLOCKED
        if self.needs_verification:
            return NEED_VERIFICATION
        return RETRYABLE_FAILURE

    def as_telemetry(self):
        """Flat, loggable record — no engine objects escape through here."""
        return {
            "outcome": self.outcome,
            "engine": self.engine,
            "verification_kind": self.verification_kind,
            "duration_seconds": round(self.duration_seconds, 3),
            "error": type(self.error).__name__ if self.error else "",
            "detail": self.detail,
        }
