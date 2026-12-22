"""Loads a desktop app's QML in a throw-away process (offscreen, software renderer) and reports problems.

Windows and QML engines are kept out of the pytest process on purpose: tearing them down in-process
corrupted the heap and killed the whole test run intermittently.
"""

import subprocess
import sys
import threading
import time
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]

_CODE = """
import os, sys, tempfile, pathlib
os.environ["QT_QPA_PLATFORM"] = "offscreen"; os.environ["QT_QUICK_BACKEND"] = "software"
from PySide6.QtGui import QGuiApplication
from PySide6.QtTest import QTest
app = QGuiApplication([])
t = pathlib.Path(tempfile.mkdtemp())
{setup}
engine = create_engine(bridge)
QTest.qWait(300)
{probe}
sys.stdout.flush(); sys.stderr.flush()
os._exit(0 if engine.rootObjects() else 3)      # skip teardown: only the load matters here
"""

_SETUPS = {
    "automation": ("from desktop.app_bridge import AppBridge\n"
                   "from desktop.automation_app import create_engine\n"
                   "bridge = AppBridge(t / 'w', t / 'k')"),
    # Signed in with a fresh workspace: the setup wizard is what loads.
    "automation_setup": ("from desktop.app_bridge import AppBridge\n"
                         "from desktop.automation_app import create_engine\n"
                         "from desktop.workspace_setup import WorkspaceLocator\n"
                         "bridge = AppBridge(t / 'w', t / 'k', locator=WorkspaceLocator(t / 'c.json', [t / 'D'], allow_temp=True))\n"
                         "bridge._signed_in, bridge._owner = True, 'user@example.test'\n"
                         "bridge._check_workspace()\n"
                         "assert bridge.stage == 'setup'"),
    # Signed in (no auth server), test mode, one synthetic campaign folder: the redesigned Dashboard.
    "dashboard": ("from desktop.app_bridge import AppBridge\n"
                  "from desktop.automation_app import create_engine\n"
                  "(t / 'w' / 'Shop A' / 'Body').mkdir(parents=True)\n"
                  "class OkAuth:\n"
                  "    user_name = 'Test User'\n"
                  "    def login(self, *a): pass\n"
                  "    def check(self): pass\n"
                  "    def sign_out(self): pass\n"
                  "    def post(self, *a, **k): return {}\n"
                  "    def get(self, *a, **k): return {}\n"
                  "bridge = AppBridge(t / 'w', t / 'k', allow_live=False, auth=OkAuth(), recheck_ms=10**7)\n"
                  "bridge.signIn('a@example.com', 'x')\n"
                  "QTest.qWait(300)\n"
                  "assert bridge.signedIn and bridge.stage == 'dashboard', bridge.stage"),
    "admin": ("from desktop.admin_bridge import AdminBridge\n"
              "from desktop.admin_app import create_engine\n"
              "bridge = AdminBridge(None)"),
}


def load(kind, probe=""):
    """Return (loaded_ok, qml_warnings). Any QML warning means a binding or syntax problem.
    `probe` is extra code run after the load (with `engine` bound); a failing assert exits non-zero."""
    r = subprocess.run([sys.executable, "-c", _CODE.format(setup=_SETUPS[kind], probe=probe)], cwd=_ROOT,
                       capture_output=True, text=True, timeout=120)
    warnings = [line for line in r.stderr.splitlines() if line.startswith("QML:")]
    return r.returncode == 0, warnings


def pump(ms):
    """Process Qt events for ms. Sleeps instead of QTest.qWait so worker threads are not starved of the GIL."""
    from PySide6.QtCore import QCoreApplication
    end = time.monotonic() + ms / 1000
    while time.monotonic() < end:
        QCoreApplication.processEvents()
        time.sleep(0.01)


def wait_for(cond, timeout=15.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        pump(10)
        if cond():
            return True
    return cond()

def join_workers(timeout=10):
    """Wait for the bridges' background threads (sign-in, snapshot, run-end check) before the next test.
    A leftover thread still talking to the previous test's TestClient while a new one starts crashed Python."""
    import time
    deadline = time.monotonic() + timeout
    for t in threading.enumerate():
        if t is not threading.main_thread() and t.daemon:
            t.join(max(0.0, deadline - time.monotonic()))


def locked_client(app):
    """TestClient whose requests run one at a time.

    Several GUI worker threads plus the test thread used to drive one TestClient concurrently (a fresh
    event loop per request); that killed the interpreter with access violations. Real clients talk to
    uvicorn over HTTP, so this only affects the test harness.
    """
    from fastapi.testclient import TestClient
    lock = threading.Lock()

    class _Locked(TestClient):
        def request(self, *args, **kwargs):
            with lock:
                return super().request(*args, **kwargs)
    return _Locked(app)
