"""Resolve only the existing engine package. Never add the old desktop to sys.path."""
import os
import sys
from importlib.machinery import PathFinder
from importlib.util import spec_from_file_location
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ENGINE = ROOT / "mail_engine"
if not (ENGINE / "__init__.py").is_file():
    candidates = [p.parent for p in ROOT.glob("*/*/mail_engine/__init__.py")
                  if (p.parent / "utils/path_helper.py").is_file()]
    if len(candidates) != 1:
        raise RuntimeError("Expected exactly one existing engine below the project root")
    ENGINE = candidates[0]


class EngineMount:
    """Use the original loaders and resources. Map runtime anchors to the UI root.

    Only these two modules derive runtime directories from __file__. Their
    spec.origin and code filenames stay at the actual, unmodified sources.
    """
    anchors = {"mail_engine.utils.path_helper", "mail_engine.cli"}

    @classmethod
    def find_spec(cls, fullname, path=None, target=None):
        if fullname == "mail_engine.desktop_entry":
            return spec_from_file_location(fullname, ENGINE.parent / "main.py")
        if fullname in cls.anchors:
            spec = PathFinder.find_spec(fullname, path)
            if spec and spec.origin:
                spec.has_location = False
                spec.loader = RuntimeAnchor(spec.loader)
            return spec


class RuntimeAnchor:
    def __init__(self, loader):
        self.loader = loader

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        module.__file__ = str(ROOT / Path(module.__spec__.origin).relative_to(ENGINE.parent))
        self.loader.exec_module(module)


os.environ["PYTHON_DOTENV_DISABLED"] = "1"
sys.dont_write_bytecode = True
if ENGINE.parent != ROOT:
    sys.meta_path.insert(sys.meta_path.index(PathFinder), EngineMount)


def use_live_runtime():
    """Use the engine's own config and driver for source launches, before importing the UI."""
    EngineMount.anchors.discard("mail_engine.utils.path_helper")

