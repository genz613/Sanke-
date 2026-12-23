"""Regression tests for the 23 December 2026 QA report (desktop and packaging). Synthetic data only."""

import argparse
import importlib.util
import json
import sys
import time
import types
from pathlib import Path
from unittest.mock import Mock

import pytest

pytest.importorskip("PySide6")
from openpyxl import Workbook, load_workbook  # noqa: E402
from PySide6.QtCore import QCoreApplication  # noqa: E402

from desktop import app_bridge, reports_bridge, sender_admin  # noqa: E402
from desktop.admin_bridge import AdminBridge  # noqa: E402
from desktop.app_bridge import AppBridge  # noqa: E402
from desktop.auth_client import AuthClient, AuthError  # noqa: E402
from desktop.common import read_auth_url  # noqa: E402
from desktop.recipient_admin import apply_import, list_summary, preview_import  # noqa: E402
from desktop.schedules_bridge import schedule_key, schedule_problem  # noqa: E402
from tests.unit.qml_smoke import join_workers, pump, wait_for  # noqa: E402

BUILD = Path(__file__).resolve().parents[2] / "packaging" / "build_desktop.py"


@pytest.fixture(scope="module")
def qapp():
    return QCoreApplication.instance() or QCoreApplication([])


class SlowAuth:
    def __init__(self, delay=0.0, error=None):
        self.user_name, self.delay, self.error, self.sent = "Test User", delay, error, []

    def login(self, email, password):
        pass

    def check(self):
        time.sleep(self.delay)
        if self.error:
            raise self.error

    def get(self, path):
        time.sleep(self.delay)
        if path == "/admin/password-requests":
            return []
        return {"status": "approved"} if path == "/auth/status" else [{"id": 1, "email": "u@example.test"}]

    def post(self, path, body=None):
        self.sent.append(path)
        if self.error:
            raise self.error

    def sign_out(self):
        pass


@pytest.fixture
def make(qapp, tmp_path):
    made = []

    def bridge(auth):
        b = AppBridge(tmp_path / "w", tmp_path / "k", auth=auth, recheck_ms=10**7)
        made.append(b)
        b.signIn("a@example.test", "x")
        assert wait_for(lambda: b.signedIn)
        return b
    yield bridge
    for b in made:
        b.stop()
        assert wait_for(lambda b=b: b.state not in ("running", "paused", "stopping"))
    join_workers()


# --------------------------------------------------------------------- sign-in address
def test_release_address_is_compiled_in_and_cannot_be_overridden(tmp_path, monkeypatch):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "auth.json").write_text(json.dumps({"url": "http://127.0.0.1:1"}))
    assert read_auth_url(tmp_path) == "http://127.0.0.1:1"                       # from source
    monkeypatch.setenv("AUTOMATION_AUTH_URL", "http://localhost:2")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setitem(sys.modules, "desktop._release", types.SimpleNamespace(AUTH_URL="https://auth.example.test"))
    assert read_auth_url(tmp_path) == "https://auth.example.test"


def test_build_refuses_a_missing_or_local_address():
    spec = importlib.util.spec_from_file_location("build_desktop", BUILD)
    build = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(build)
    assert build.release_url("https://auth.example.test/") == "https://auth.example.test"
    for bad in ("", "http://127.0.0.1:8765", "http://auth.example.test", "https://", "https://a.test/api"):
        with pytest.raises(argparse.ArgumentTypeError):
            build.release_url(bad)


# --------------------------------------------------------------------- schedule
def test_schedule_needs_a_whole_name_and_a_cap(monkeypatch):
    assert schedule_key("Dhruv Patel") == schedule_key("dev") == schedule_key("Bingo 2") == "Dhruv : Bingo"
    assert schedule_key("GrowMore") == schedule_key(" grow  more x") == "Grow More"
    assert schedule_key("a JGM73") == "JGM73"
    assert schedule_key("Bingo_2") == schedule_key("Dev2") == "Dhruv : Bingo"
    for name in ("Devika Rao", "Devon Lee", "Dhruvil", "Growmoremart", "Priya Shah", ""):
        assert schedule_key(name) == "" and "no sending schedule" in schedule_problem(name, "Monday")
    limits = {"emails": [1, 1], "bcc": [1, 1], "recipient_cap": 5}
    monkeypatch.setattr("mail_engine.config.FOLDERS_CONFIG", {"Dhruv : Bingo": {"Monday": limits, "Friday": {
        **limits, "recipient_cap": None}}})
    assert schedule_problem("Dev", "Monday") == ""
    assert "no sending schedule" in schedule_problem("Dev", "Sunday") and "cap" in schedule_problem("Dev", "Friday")


# --------------------------------------------------------------------- session
def test_start_does_not_block_the_window_and_sign_out_cancels_it(make):
    b = make(SlowAuth(delay=0.6))
    begun = time.monotonic()
    b.start()
    assert time.monotonic() - begun < 0.3 and not b.canStart
    b.signOut()
    pump(900)
    assert b.state == "idle" and b.canStart and not b.signedIn


def test_expired_session_is_not_called_withdrawn(make):
    b = make(SlowAuth(error=AuthError("token_expired", "Your session has expired. Sign in again.", 401)))
    b.start()
    assert wait_for(lambda: not b.signedIn)
    assert b.authMessage == "Your session has expired. Sign in again."


def test_token_is_renewed_halfway_and_never_after_sign_out():
    paths = []

    def call(method, path, body=None, token=None):
        paths.append((path, token))
        if path == "/auth/refresh" and client.user_name == "leaving":
            client.sign_out()
        return 200, {"access_token": f"t{len(paths)}", "expires_in": 1000, "full_name": "U"}
    client = AuthClient(call)
    client.login("a@example.test", "x")
    client.check()
    assert [p for p, _ in paths] == ["/auth/login", "/auth/me"]
    client._renew_at = 0
    client.check()
    client.check()
    assert paths[-2:] == [("/auth/refresh", "t1"), ("/auth/me", "t4")]
    client._renew_at, client.user_name = 0, "leaving"
    client.check()
    assert not client.signed_in


def test_log_is_not_shown_to_the_next_user(make):
    b = make(SlowAuth())
    b.start()
    assert wait_for(lambda: b.logText)
    b.stop()
    assert wait_for(lambda: b.canStart)
    b.signOut()
    b.signIn("a@example.test", "x")
    assert wait_for(lambda: b.signedIn) and b.logText                             # same person: kept
    b.signOut()
    b.signIn("b@example.test", "x")
    assert wait_for(lambda: b.signedIn) and not b.logText


def test_paused_run_does_not_refresh_the_dashboard_all_the_time(make):
    b = make(SlowAuth())
    b.start()
    assert wait_for(lambda: b.state == "running")
    b.pause()
    assert wait_for(lambda: b.pausedWorkers == 1)
    pump(500)
    seen = []
    b.stateChanged.connect(lambda: seen.append(1))
    pump(1300)
    assert seen == []


def test_snapshot_upload_is_retried_only_when_the_server_is_unreachable(tmp_path, monkeypatch):
    monkeypatch.setattr(app_bridge, "_RETRY_AFTER", (0, 0))
    for status, tries in ((0, 3), (503, 3), (422, 1)):
        auth = SlowAuth(error=AuthError("x", "x", status))
        app_bridge._send_snapshot(tmp_path, auth)
        assert len(auth.sent) == tries


def test_admin_data_does_not_come_back_after_sign_out(qapp):
    auth = SlowAuth(delay=0.15)
    b = AdminBridge(auth)
    b.signIn("admin@example.test", "x")
    assert wait_for(lambda: b.signedIn)
    b.signOut()
    pump(1000)
    assert b.users == [] and not b.authBusy and not b.signedIn


# --------------------------------------------------------------------- lists and reports
def sender_book(folder):
    folder.mkdir()
    book = Workbook()
    book.active.append(["Email", "Password"])
    book.active.append(["a@example.test", "=text"])
    book.active["B2"].data_type = "s"
    book.active.append(["b@example.test", "plain"])
    book.save(folder / "sender_list.xlsx")
    return folder


def test_excel_password_starting_with_equals_is_never_lost(tmp_path):
    camp = sender_book(tmp_path / "C")
    sender_admin.add_sender(camp, "c@example.test", "=abc123")
    sender_admin.edit_sender(camp, "b@example.test", new_password="changed")
    assert sender_admin.sender_password(camp, "a@example.test") == "=text"         # an existing one survives
    assert sender_admin.sender_password(camp, "c@example.test") == "=abc123"
    csv = tmp_path / "D"
    csv.mkdir()
    (csv / "sender_list.csv").write_text("Email,Password\na@example.test,x\n")
    sender_admin.add_sender(csv, "c@example.test", "=abc123")
    assert sender_admin.sender_password(csv, "c@example.test") == "=abc123"


def test_report_copy_hides_passwords_and_leaves_the_list_alone(tmp_path):
    source = sender_book(tmp_path / "C") / "sender_list.xlsx"
    before = source.read_bytes()
    out = tmp_path / "out"
    out.mkdir()
    rows = list(load_workbook(sender_admin.masked_copy(source, out)).active.values)
    assert rows[1:] == [("a@example.test", sender_admin.MASK), ("b@example.test", sender_admin.MASK)]
    assert source.read_bytes() == before


def test_append_import_is_as_strict_as_replace(tmp_path):
    camp = tmp_path / "C"
    camp.mkdir()
    (camp / "recipient_list.csv").write_text("Email\nold@example.test\n")
    new = tmp_path / "new.csv"
    new.write_text("Email\ngood@example.test\ntwo..dots@example.test\n" + "a" * 70 + "@example.test\n")
    assert preview_import(camp, new)["invalid"] == preview_import(camp, new, replace=True)["invalid"] == 2
    apply_import(camp, new)
    assert list_summary(camp)["valid"] == 2


def test_dashboard_loads_in_the_background_and_drops_late_results(qapp, tmp_path, monkeypatch):
    root = {"path": str(tmp_path)}

    def slow(path, today):
        time.sleep(0.4)
        return {"cards": {"sender_ids": 9}}, {"totals": {"sender_ids": 9}, "senders": []}
    monkeypatch.setattr(reports_bridge, "_build_dashboard", slow)
    b = reports_bridge.ReportsBridge(lambda: root["path"], background=True)
    begun = time.monotonic()
    b.refreshDashboard()
    assert time.monotonic() - begun < 0.3
    assert wait_for(lambda: b.dashboard.get("cards") == {"sender_ids": 9})
    b.refreshDashboard()
    root["path"] = ""                                                              # signed out while loading
    b.refreshDashboard()
    pump(700)
    assert b.dashboard == {}


def test_chart_and_report_follow_midnight(qapp, tmp_path):
    b = reports_bridge.ReportsBridge(lambda: str(tmp_path), today="2026-12-20")     # a Sunday
    b.refreshDashboard()
    b._now = Mock(return_value="2026-12-21")
    b.refreshDashboard()
    b.refresh()
    assert b.chart["buckets"][0]["key"] == "2026-12-21" and b.periodLabel == "21 Dec 2026"
