"""Exercise the actual dashboard and CLI in isolation. Never process a campaign."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("PySide6")

PROBE = r"""
import os
import sys
import threading
from pathlib import Path
from unittest.mock import Mock, patch
from PySide6.QtCore import QObject, QMetaObject
from PySide6.QtQuick import QQuickWindow
from desktop import automation_app as ui
from desktop.consent import record_consent
from desktop.workspace_setup import MARKER, WorkspaceLocator
from engine_location import ENGINE
from mail_engine import cli
from mail_engine.config import config
from mail_engine.failed_checker import capture_failure, get_failed_checker
from tests.unit.test_failed_checker import FakeDriver
from tests.unit.qml_smoke import wait_for, join_workers

root = Path(sys.argv[1])
workspace = root / "workspace"
(workspace / "Body").mkdir(parents=True)
(workspace / "Campaign 1").mkdir()
(workspace / "Campaign 1" / "sender_list.csv").write_text("ignore")
for name in ("sender_list.csv", "recipient_list.csv", "subjects.txt", "Body/body.md"):
    (workspace / name).write_text("synthetic")

app = ui.create_application()
auth = Mock(user_name="Dhruv Patel")
locator = WorkspaceLocator(root / "config/workspace.json", [workspace], allow_temp=True)
with patch.object(ui, "build_auth", return_value=auth), patch.object(ui, "WorkspaceLocator", return_value=locator):
    bridge = ui.create_bridge(root)
assert bridge.mode == "test" and bridge.state == "idle"      # never opens ready to send
bridge.setMode("live")
bridge.start()
assert bridge.state == "idle" and "Sign in" in bridge.message
bridge.signIn("tester@example.test", "synthetic")
assert wait_for(lambda: bridge.stage == "dashboard")
assert [c["name"] for c in bridge.workspaces] == ["Dhruv Patel"]
assert not (workspace / "Campaign 1" / "Body").exists()
failed = workspace / "Failed"
assert failed.is_dir() and not list(failed.iterdir())
original_failure_root = get_failed_checker().root
from mail_engine import desktop_entry
assert Path(desktop_entry.__file__).resolve() == ENGINE.parent / "main.py"
engine = ui.create_engine(bridge)
win = engine.rootObjects()[0]
win.findChild(QObject, "navSchedules").clicked.emit()
assert bridge.schedule_campaign == "Dhruv Patel"
assert engine._schedules.folder == "Dhruv : Bingo"
marker = workspace / MARKER
ownership = marker.read_bytes()
try:
    marker.write_text("{}", encoding="utf-8")
    assert not engine._schedules.select("Monday")
    engine._schedules.refresh()
    assert not engine._schedules.rows
finally:
    marker.write_bytes(ownership)
win.setProperty("pageIndex", 0)
button = win.findChild(QObject, "playButton")
assert button.property("enabled")
assert Path(cli.__spec__.origin).resolve() == ENGINE / "cli.py"
calls = []
release = threading.Event()

def intercept(folders, process_folder):
    result = capture_failure(FakeDriver(), stage="send", operation="synthetic failure")
    assert result.folder.parent == failed
    assert result.folder.joinpath("screenshot.png").read_bytes().startswith(b"\x89PNG")
    assert "page_url: https://outlook.live.com/mail/0/inbox" in result.folder.joinpath("link.txt").read_text()
    assert result.folder.joinpath("metadata.html").is_file()
    calls.append((os.getpid(), threading.get_ident(), config.workspace_root(), folders))
    assert release.wait(8)
    return []

with (patch("desktop.outlook_check.require_firefox"),
      patch("mail_engine.browser.browser_manager.BrowserManager._find_browser_path", return_value="synthetic"),
      patch("mail_engine.config.ConfigManager"),
      patch.dict(sys.modules, {"win32com.client": None}),
      patch.object(cli, "_process_discovered_folders", intercept)):
    QMetaObject.invokeMethod(button, "clicked")
    assert wait_for(lambda: "consent" in bridge.message, 10) and not calls and bridge.state == "idle"
    evidence = root / "evidence.txt"
    evidence.write_text("synthetic")
    record_consent(workspace, basis="explicit_opt_in", evidence_path=evidence, optout_method="reply STOP",
                   attested_by="Synthetic Tester", recipients_attested=1, key_path=root / "config/consent.key")
    QMetaObject.invokeMethod(button, "clicked")
    assert wait_for(lambda: bool(calls), 10), bridge.message
    assert bridge.state == "running" and not button.property("enabled")
    bridge.start()
    pid, thread, folder, names = calls[0]
    assert pid == os.getpid() and thread != threading.get_ident()
    assert folder == str(workspace) and names == ["Dhruv Patel"]
    assert len(calls) == 1 and auth.check.call_count == 2
    win.close()
    assert bridge.state == "stopping" and win.isVisible()
    release.set()
    assert wait_for(lambda: bridge.state == "stopped" and not win.isVisible())
    join_workers()
assert get_failed_checker().root == original_failure_root
assert len(list(failed.iterdir())) == 1
with patch.object(desktop_entry, "main", side_effect=RuntimeError("synthetic run crash")):
    try:
        bridge._run_live()
    except RuntimeError as exc:
        assert str(exc) == "synthetic run crash"
    else:
        raise AssertionError("run error did not propagate")
assert get_failed_checker().root == original_failure_root
assert len(list(failed.iterdir())) == 2
assert any("synthetic run crash" in p.read_text(encoding="utf-8") for p in failed.glob("*/link.txt"))
os._exit(0)
"""


def test_play_uses_original_cli_in_desktop_process(tmp_path):
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", QT_QUICK_BACKEND="software")
    subprocess.run([sys.executable, "-c", PROBE, str(tmp_path)], cwd=Path(__file__).resolve().parents[2],
                   env=env, check=True, timeout=40)
