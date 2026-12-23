"""Helpers shared by Automation.exe and Admin.exe. Must not import the engine (Admin.exe is built without it)."""

import json
import os
import sys
from pathlib import Path

import desktop

# Not __file__ of an entry script: when frozen, an entry script sits one level above the package.
QML_DIR = Path(desktop.__file__).parent / "qml"


def project_root():
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


def read_auth_url(root):
    """A packaged app uses only the address compiled into it, so approval cannot be bypassed by editing a file.
    From source: AUTOMATION_AUTH_URL, else config/auth.json {"url": ...}; None if unset."""
    if getattr(sys, "frozen", False):
        from desktop._release import AUTH_URL  # written by packaging/build_desktop.py
        return AUTH_URL
    url = os.environ.get("AUTOMATION_AUTH_URL")
    cfg = root / "config" / "auth.json"
    if not url and cfg.exists():
        try:
            url = json.loads(cfg.read_text(encoding="utf-8")).get("url")
        except (OSError, ValueError):
            url = None
    return url or None

def force_light(app):
    """The SkyBlue theme is light-only. Without this, Windows dark mode turns the Basic style's input fields black."""
    from PySide6.QtCore import Qt
    app.styleHints().setColorScheme(Qt.ColorScheme.Light)
