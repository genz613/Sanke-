"""Failed Checker — diagnostic-only evidence collector for unresolved browser failures.

See ``checker.py`` for the contract. Public API::

    from mail_engine.failed_checker import capture_failure
    capture_failure(driver, stage="compose", operation="find BCC field",
                    exception=exc, worker_id=3)
"""

from .checker import CaptureResult, FailedChecker, capture_failure, get_failed_checker

__all__ = ["CaptureResult", "FailedChecker", "capture_failure", "get_failed_checker"]
