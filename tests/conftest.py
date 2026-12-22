"""Suite-wide safety net for Failed Checker.

Production code now calls ``capture_failure`` on unresolved-failure paths. Many
existing tests drive those paths with mock drivers, so every test gets a default
checker rooted in its own temp directory — a test run can never create a
``Failed/`` folder in the project. Tests that need to inspect captures use
``failed_dir`` (or build their own ``FailedChecker``).
"""

import engine_location  # noqa: F401
import pytest

from mail_engine.failed_checker import FailedChecker, checker as _checker_module


@pytest.fixture(autouse=True)
def failed_dir(tmp_path, monkeypatch):
    root = tmp_path / "Failed"
    monkeypatch.setattr(_checker_module, "_default", FailedChecker(root=root))
    return root

# The mock-only acceptance unit tests inspect the original CLI probes.
# Expose only their package, never the legacy desktop or its data.
import sys
from importlib.machinery import PathFinder
from importlib.util import module_from_spec
spec = PathFinder.find_spec("acceptance", [str(engine_location.ENGINE.parent)])
if spec:
    sys.modules["acceptance"] = module_from_spec(spec)
    spec.loader.exec_module(sys.modules["acceptance"])
