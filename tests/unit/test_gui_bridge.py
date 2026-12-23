"""GUI bridge and QML load, headless (offscreen). Test mode only: simulated engine, synthetic folders."""

import os
import time

import pytest

pytest.importorskip("PySide6")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

from PySide6.QtCore import QCoreApplication  # noqa: E402

from desktop.app_bridge import AppBridge  # noqa: E402
from mail_engine.automation.run_control import control  # noqa: E402
from tests.unit.qml_smoke import join_workers, load as load_qml, pump, wait_for  # noqa: E402


class _OkAuth:
    """Stand-in auth client that always accepts; the real one is covered in test_gui_auth.py."""
    user_name = "Test User"

    def login(self, *a):
        pass

    def register(self, *a):
        pass

    def check(self):
        pass

    def sign_out(self):
        pass


@pytest.fixture(scope="module")
def qapp():
    return QCoreApplication.instance() or QCoreApplication([])


@pytest.fixture
def bridge(qapp, tmp_path):
    control.reset()
    root = tmp_path / "workspace"
    (root / "Shop A" / "Body").mkdir(parents=True)
    b = AppBridge(root, tmp_path / "consent.key", allow_live=False, auth=_OkAuth(), recheck_ms=10**7)
    b.signIn("a@example.com", "x")
    assert wait_for(lambda: b.signedIn)
    yield b
    b.stop()
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and not b.canStart:
        pump(20)
    join_workers()
    control.reset()


def test_qml_loads_without_errors():
    ok, warnings = load_qml("automation")
    assert ok and not warnings, warnings

def test_start_pause_resume_stop_in_test_mode(bridge):
    assert bridge.mode == "test" and bridge.state == "idle" and bridge.canStart
    bridge.start()
    assert wait_for(lambda: "account sim1" in bridge.logText)
    assert bridge.state == "running" and bridge.canPause and bridge.canStop and not bridge.canStart
    assert "nothing is sent" in bridge.logText

    bridge.pause()
    assert bridge.state == "paused" and bridge.canResume
    assert wait_for(lambda: bridge.pausedWorkers == 1)
    held = bridge.logText
    pump(400)
    assert bridge.logText == held                      # no progress while paused

    bridge.resume()
    assert wait_for(lambda: bridge.logText != held)

    bridge.stop()
    assert wait_for(lambda: bridge.state == "stopped")
    assert bridge.canStart


def test_live_mode_cannot_be_enabled_in_this_build(bridge):
    bridge.setMode("live")
    assert bridge.mode == "test" and "disabled" in bridge.message


def test_live_start_requires_an_account_workspace(qapp, tmp_path):
    control.reset()
    root = tmp_path / "workspace"
    camp = root / "Shop"
    (camp / "Body").mkdir(parents=True)
    (camp / "recipient_list.xlsx").write_bytes(b"synthetic")
    b = AppBridge(root, tmp_path / "consent.key", allow_live=True, auth=_OkAuth(), recheck_ms=10**7)
    b.signIn("a@example.com", "x")
    assert wait_for(lambda: b.signedIn)
    b.setMode("live")
    assert b.mode == "live"
    b.start()
    assert wait_for(lambda: "verify your workspace" in b.message) and b.state == "idle"


def test_workspace_creation_and_validation(bridge):
    bridge.createWorkspace("Shop B")
    names = [w["name"] for w in bridge.workspaces]
    assert "Shop B" in names and bridge.readyCount == 0
    bridge.createWorkspace("../escape")
    assert "invalid workspace name" in bridge.message

@pytest.mark.skipif(os.name != "nt", reason="offscreen platforms report no colour scheme; checked on Windows")
def test_apps_force_light_scheme_so_inputs_are_not_black_in_windows_dark_mode():
    import subprocess
    import sys
    code = ("from PySide6.QtGui import QGuiApplication; from PySide6.QtCore import Qt; "
            "from desktop.common import force_light; a = QGuiApplication([]); force_light(a); "
            "import os; os._exit(0 if a.styleHints().colorScheme() == Qt.ColorScheme.Light else 3)")
    env = {k: v for k, v in os.environ.items() if k != "QT_QPA_PLATFORM"}   # this module forces offscreen
    assert subprocess.run([sys.executable, "-c", code], env=env, timeout=60).returncode == 0
    for name in ("automation_app.py", "admin_app.py"):   # both launchers must call it
        src = open(os.path.join(os.path.dirname(__file__), "..", "..", "desktop", name), encoding="utf-8").read()
        assert "force_light(app)" in src


# ------------------------------------------------------------- redesigned Dashboard ("Automation")
_DASHBOARD_PROBE = r'''
from PySide6.QtCore import QObject, QMetaObject
from PySide6.QtQuick import QQuickWindow, QQuickItem  # noqa: F401  (typed lookups)
win = engine.rootObjects()[0]
win.setProperty("pageIndex", 0)
def obj(name):
    o = win.findChild(QObject, name)
    assert o is not None, name
    return o
def wait(cond, ms=8000):
    for _ in range(ms // 50):
        if cond(): return True
        QTest.qWait(50)
    return cond()
def click(name):
    QMetaObject.invokeMethod(obj(name), "clicked")
def on(name):
    return obj(name).property("enabled")

# Wireframe parts are present; the old boxes are gone.
assert obj("dashboardTitle").property("text") == "Automation"
for name in ("chartPanel", "chartPlot", "printReport", "editReport", "cardSenders", "cardRecipients",
             "cardProblems", "usedPanel", "usedList", "problemPanel", "problemList", "problemSearch",
             "problemCategory", "unlockField", "guideButton", "period_week", "period_month", "period_year"):
    obj(name)
for old in ("problemsGrid", "senderStates", "activityList", "dailyChart", "cardTodayRun", "problemPopup"):
    assert win.findChild(QObject, old) is None, old
assert obj("cardSenders").property("title") == "Total Senders Count"
assert obj("cardRecipients").property("title") == "Total Recipients Count"
assert obj("cardProblems").property("title") == "Blocked / Problems / Limit Reached"

# Graph period controls drive the local chart.
reports = engine._reports
assert reports.chart["kind"] == "week" and len(reports.chart["buckets"]) == 7
click("period_year"); assert reports.chart["kind"] == "year" and len(reports.chart["buckets"]) == 12
click("period_month"); assert reports.chart["kind"] == "month"
click("period_week")
click("editReport"); assert obj("editPopup").property("opened") or wait(lambda: obj("editPopup").property("visible"))
QMetaObject.invokeMethod(obj("editPopup"), "close")
click("guideButton"); assert wait(lambda: obj("guidePopup").property("visible"))
QMetaObject.invokeMethod(obj("guidePopup"), "close")

# Passwords: nothing to reveal or copy before re-authentication.
assert not engine._credentials.unlocked
click("printReport"); assert wait(lambda: obj("printPopup").property("visible"))
assert not on("printSenderReport") and not on("saveSenderReport")
QMetaObject.invokeMethod(obj("printPopup"), "close")

# Play / Pause / Stop follow the engine state (test mode: simulated, nothing is sent).
assert on("playButton") and not on("pauseButton") and not on("stopButton")
click("playButton")
assert wait(lambda: bridge.state == "running")
assert wait(lambda: on("pauseButton") and on("stopButton") and not on("playButton"))
click("pauseButton")
assert wait(lambda: bridge.state == "paused")
assert wait(lambda: on("playButton") and not on("pauseButton") and on("stopButton"))
click("playButton")                                  # resumes, does not start a second run
assert wait(lambda: bridge.state == "running")
click("stopButton")
assert wait(lambda: bridge.state in ("stopped", "finished"), 15000)
assert wait(lambda: on("playButton") and not on("pauseButton") and not on("stopButton"))
print("DASHBOARD-OK")
'''


def test_redesigned_dashboard_controls_and_layout():
    ok, warnings = load_qml("dashboard", _DASHBOARD_PROBE)
    assert ok and not warnings, warnings


def test_outlook_check_refuses_until_the_inputs_are_complete(bridge, monkeypatch):
    assert not bridge.startOutlookCheck("not-an-email", "pw", True) and "e-mail" in bridge.checkMessage
    assert not bridge.startOutlookCheck("t@example.test", "pw", False) and "own test account" in bridge.checkMessage
    monkeypatch.setattr("desktop.outlook_check.firefox_path", lambda: None)
    assert not bridge.startOutlookCheck("t@example.test", "pw", True)
    assert "Firefox is not installed" in bridge.checkMessage and not bridge.checkRunning


def test_browser_test_start_is_refused_with_a_clear_message_when_firefox_is_missing(qapp, tmp_path, monkeypatch):
    monkeypatch.setattr("desktop.outlook_check.firefox_path", lambda: None)
    control.reset()
    b = AppBridge(tmp_path / "w", tmp_path / "k", allow_live=False, auth=_OkAuth(), recheck_ms=10**7,
                  browser_test=True)
    b.signIn("a@example.com", "x")
    assert wait_for(lambda: b.signedIn)
    b.start()
    assert wait_for(lambda: "Firefox is not installed" in b.message) and b.state == "idle"
