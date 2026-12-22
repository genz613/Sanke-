"""Schedule editing uses an isolated copy and never changes the live schedule."""

import datetime

import pytest

pytest.importorskip("PySide6")

from desktop.schedules_bridge import SchedulesBridge
from tests.unit.qml_smoke import load

SCHEDULE = """# Weekly folder limits
folders:
  JGM73:
    Monday: { emails: [40, 42], bcc: [15, 20] } # 800-840
    Tuesday: { emails: [40, 42], bcc: [15, 20] } # 800-840
  'Dhruv : Bingo':
    Monday: { emails: [32, 36], bcc: [20, 22] } # 704-792
"""


def test_save_preserves_unselected_days_and_yaml_comments(tmp_path):
    path = tmp_path / "schedules.yaml"
    path.write_bytes(SCHEDULE.encode("utf-8"))
    saved = []
    bridge = SchedulesBridge(path, lambda: True, lambda: True, lambda: "Dhruv : Bingo", on_saved=saved.append)
    bridge.refresh()
    assert bridge.folder == "Dhruv : Bingo"
    assert [row["day"] for row in bridge.rows] == ["Monday"]
    assert bridge.rows[0]["recipient_cap"] == 800
    assert not bridge.select("Tuesday")  # configured in JGM73 only
    assert bridge.select("Monday")
    assert bridge.save("751", "18", "21")
    assert path.read_text(encoding="utf-8") == SCHEDULE.replace(
        "emails: [32, 36], bcc: [20, 22] } # 704-792",
        "recipient_cap: 751, emails: [32, 35], bcc: [18, 21] } # 672-735")
    assert saved[-1]["Dhruv : Bingo"]["Monday"] == {"emails": [32, 35], "bcc": [18, 21], "recipient_cap": 751}
    bridge.refresh()
    assert bridge.select("Monday")
    assert bridge.selected["bcc"] == [18, 21]
    assert bridge.selected["recipient_cap"] == 751
    assert bridge.save("400", "18", "20")
    assert bridge.rows[0]["emails"] == "20"
    assert "recipient_cap: 400, emails: [20, 20]" in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("values", [("0", "1", "2"), ("800", "3", "2"), ("800", "0", "2"),
                                     ("1", "1", "2"), ("1.5", "1", "2"), ("800", "", "2")])
def test_invalid_ranges_do_not_write(tmp_path, values):
    path = tmp_path / "schedules.yaml"
    path.write_text(SCHEDULE, encoding="utf-8")
    before = path.read_bytes()
    bridge = SchedulesBridge(path, lambda: True, lambda: True, lambda: "JGM73")
    bridge.refresh()
    assert bridge.select("Monday")
    assert not bridge.save(*values)
    assert bridge.messageIsError and path.read_bytes() == before


def test_signed_out_busy_and_changed_file_are_protected(tmp_path):
    path = tmp_path / "schedules.yaml"
    path.write_text(SCHEDULE, encoding="utf-8")
    state = {"authorized": True, "idle": True, "folder": "JGM73"}
    bridge = SchedulesBridge(path, lambda: state["authorized"], lambda: state["idle"], lambda: state["folder"])
    bridge.refresh()
    assert bridge.select("Monday")
    before = path.read_bytes()
    state["idle"] = False
    assert not bridge.save("800", "15", "20")
    state.update(idle=True, authorized=False)
    assert not bridge.save("800", "15", "20")
    assert path.read_bytes() == before
    state.update(authorized=True, folder="Dhruv : Bingo")
    assert not bridge.save("800", "15", "20")
    assert path.read_bytes() == before
    state["folder"] = "JGM73"
    path.write_bytes(before + b"# external edit\n")
    assert not bridge.save("800", "15", "20")
    assert path.read_bytes() == before + b"# external edit\n"
    bridge.refresh()
    assert bridge.select("Monday")
    assert bridge.save("800", "15", "20")


def test_missing_or_invalid_yaml_reports_error(tmp_path):
    path = tmp_path / "schedules.yaml"
    bridge = SchedulesBridge(path, lambda: True, lambda: True, lambda: "JGM73")
    bridge.refresh()
    assert bridge.messageIsError and not bridge.rows
    path.write_text("folders: [", encoding="utf-8")
    bridge.refresh()
    assert bridge.messageIsError and not bridge.rows


def test_qml_page_saves_limits_for_the_running_engine():
    today = datetime.datetime.now().strftime("%A")
    probe = r'''
from PySide6.QtCore import QObject
from mail_engine import config as settings
import yaml
win = engine.rootObjects()[0]
path = t / "schedules.yaml"
old = {"folders": {
    "JGM73": {"Monday": {"emails": [40, 42], "bcc": [15, 20]}},
    "Dhruv : Bingo": {"TODAY": {"emails": [32, 36], "bcc": [20, 22]}},
    "Grow More": {"Monday": {"emails": [32, 36], "bcc": [20, 22]}},
}}
path.write_text(yaml.safe_dump(old, sort_keys=False), encoding="utf-8")
engine._schedules._path = path
bridge._auth.user_name = "Dhruv Tester"
def obj(name):
    control = win.findChild(QObject, name)
    assert control is not None, name
    return control
obj("navSchedules").clicked.emit()
assert win.property("pageIndex") == 5
assert engine._schedules.folder == "Dhruv : Bingo"
assert engine._schedules.rows == [{"day": "TODAY", "emails": "36", "bcc": "20 – 22", "recipient_cap": 800}]
def edit_day():
    obj("scheduleTable").act.emit("edit", engine._schedules.rows[0])
    assert obj("scheduleEditor").property("visible")
edit_day()
assert obj("scheduleRecipientCap").property("text") == "800"
assert obj("scheduleCalculatedEmails").property("text").endswith(": 36")
obj("scheduleBccMax").setProperty("text", "20")
assert obj("scheduleCalculatedEmails").property("text").endswith(": 40")
obj("scheduleBccMin").setProperty("text", "99")
assert not obj("scheduleSave").property("enabled")
assert "cannot exceed" in obj("scheduleEditorMessage").property("text")
obj("scheduleCancel").clicked.emit()
edit_day()
assert obj("scheduleRecipientCap").property("text") == "800"
assert obj("scheduleBccMax").property("text") == "22"
for name, value in [("scheduleRecipientCap", "751"), ("scheduleBccMin", "18"), ("scheduleBccMax", "21")]:
    obj(name).setProperty("text", value)
assert obj("scheduleCalculatedEmails").property("text").endswith(": 35")
obj("scheduleSave").clicked.emit()
assert not engine._schedules.messageIsError
assert not obj("scheduleEditor").property("visible")
assert engine._schedules.rows[0]["emails"] == "35"
old["folders"]["Dhruv : Bingo"]["TODAY"] = {"emails": [32, 35], "bcc": [18, 21], "recipient_cap": 751}
assert yaml.safe_load(path.read_text(encoding="utf-8")) == old
runtime = settings.AppConfig()
runtime.set_active_folder("Bingo")
assert (runtime.EMAILS_PER_ACCOUNT_MIN, runtime.EMAILS_PER_ACCOUNT_MAX) == (32, 35)
assert (runtime.BCC_PER_EMAIL_MIN, runtime.BCC_PER_EMAIL_MAX) == (18, 21)
assert runtime.DAILY_RECIPIENT_CAP == 751
obj("reloadSchedule").clicked.emit()
edit_day()
assert obj("scheduleBccMax").property("text") == "21"
assert obj("scheduleRecipientCap").property("text") == "751"
bridge.signOut()
assert not engine._schedules.rows
assert not obj("scheduleEditor").property("visible")
'''.replace("TODAY", today)
    ok, warnings = load("dashboard", probe)
    assert ok and not warnings, warnings
