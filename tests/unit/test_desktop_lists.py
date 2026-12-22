"""Desktop workspace integration. Temporary example.test files only."""
from openpyxl import Workbook

from desktop.list_campaign import ListCampaign
from desktop.recipients_bridge import RecipientsBridge
from desktop.senders_bridge import SendersBridge
from desktop.workspace_setup import import_file
from tests.unit.qml_smoke import load


def test_workspace_files_selection_and_pagination(tmp_path):
    root = tmp_path / "work"
    for name in ("Alpha", "Beta"):
        folder = root / name
        folder.mkdir(parents=True)
        for kind in ("sender", "recipient"):
            rows = [["Email", "Password"], [name + "@example.test", "synthetic-marker"]]
            if kind == "recipient":
                rows += [[""], ["broken"], [name.upper() + "@example.test"]]
                rows.extend([[f"r{i}@news.example.test"] for i in range(201)])
            if name == "Alpha":
                src = tmp_path / "example.test.csv"
                src.write_text("\n".join(",".join(row) for row in rows))
            else:
                src = tmp_path / "example.test.xlsx"
                book = Workbook()
                for row in rows:
                    book.active.append(row)
                book.save(src)
            import_file(folder, kind, src)
    selection = ListCampaign(lambda: str(root))
    senders = SendersBridge(selection.root_provider, selection=selection)
    recipients = RecipientsBridge(selection.root_provider, selection=selection)
    senders.refresh()
    assert senders.rows[0]["email"] == "Alpha@example.test"
    senders.setCampaign("Beta")
    assert senders.fileName == "sender_list.xlsx"
    assert senders.rows[0]["email"] == "Beta@example.test"
    assert "synthetic-marker" not in str(senders.rows)
    recipients.refresh()
    assert recipients.campaign == "Beta"
    assert recipients.summary["rows"] == 204
    assert recipients.summary["valid"] == 202
    assert recipients.summary["duplicates"] == recipients.summary["invalid"] == 1
    assert recipients.domains[1]["label"] == "news.example.test (201)"
    assert [(d["domain"], d["count"]) for d in recipients.domainSummary] == [
        ("news.example.test", 201), ("example.test", 1)
    ]
    assert len(recipients.listing["rows"]) == 100
    assert "synthetic-marker" not in str(recipients.listing)
    recipients.browse("duplicate", "", "", 0)
    duplicate, = recipients.listing["rows"]
    assert duplicate["row"] == 5 and duplicate["reason"].endswith("row 2")
    recipients.browse("invalid", "", "", 0)
    assert recipients.listing["rows"][0]["row"] == 4
    recipients.browse("all", "news.example.test", "R", 2)
    assert recipients.listing["rows"][0]["email"] == "r200@news.example.test"
    recipients.setCampaign("../Alpha")
    assert recipients.campaign == "Beta"
    recipients.setCampaign("Alpha")
    assert recipients.listing["rows"][0]["email"] == "Alpha@example.test"
    assert senders.campaign == "Alpha" and not senders.rows
    senders.refresh()
    assert senders.fileName == "sender_list.csv"
    selection.clear()
    assert not recipients.listing and not senders.rows


def test_missing_list_and_ambiguous_password_header(tmp_path):
    folder = tmp_path / "Alpha"
    folder.mkdir()
    (folder / "sender_list.csv").write_text("Email,Password\\na@example.test,marker\\n")
    second = tmp_path / "Beta"
    second.mkdir()
    (second / "recipient_list.csv").write_text("Email\\nb@example.test\\n")
    selection = ListCampaign(lambda: str(tmp_path))
    selection.preferred = "Beta"
    r = RecipientsBridge(selection.root_provider, selection=selection)
    r.refresh()
    assert r.campaign == "Beta"
    unsafe = tmp_path / "example.test.csv"
    unsafe.write_text("Email Password,Email\\nmarker,other@example.test\\n")
    assert not r.preview(unsafe.as_uri()) and not r.pending
    r.setCampaign("Alpha")
    assert r.messageIsError and not r.listing and r.campaign == "Alpha"
    import_file(folder, "recipient", unsafe)
    r.refresh()
    assert r.messageIsError and not r.listing and "marker" not in r.message


def test_real_desktop_pages_offscreen():
    ok, warnings = load("automation", r"""
from PySide6.QtCore import QObject, QPointF, Qt, QUrl
from PySide6.QtQuick import QQuickItem
import time
for name in ("Alpha", "Beta"):
    folder = t / "w" / name
    folder.mkdir(parents=True)
    (folder / "recipient_list.csv").write_text("Email\n" + name + "@example.test\ninvalid\n"
                                                + name.upper() + "@example.test\n")
    (folder / "sender_list.csv").write_text("Email,Password\n" + name + "@example.test,marker\n")
bridge._signed_in = True
bridge.setupChanged.emit()
win = engine.rootObjects()[0]
win.resize(900, 600)
win.findChild(QObject, "navSenders").clicked.emit()
engine._senders.setCampaign("Beta")
win.findChild(QObject, "navRecipients").clicked.emit()
r = engine._recipients
assert r.campaign == "Beta"
r.setCampaign("Alpha")
for _ in range(300):
    app.processEvents()
    time.sleep(0.01)
    if not r.busy:
        break
assert r.listing["rows"][0]["email"] == "Alpha@example.test"
table = win.findChild(QQuickItem, "recipientTable")
assert table.property("clickableRows")
assert r.domainSummary[0]["count"] == 1
QTest.qWait(50)
QTest.mouseClick(win, Qt.LeftButton, Qt.NoModifier, table.mapToScene(QPointF(30, 60)).toPoint())
assert not table.property("clickableRows")
assert r.listing["matches"] == 1 and r.listing["rows"][0]["email"] == "Alpha@example.test"
assert r.listing["rows"][0]["category"] == "Format checked"
toggle = win.findChild(QObject, "recipientViewToggle")
toggle.clicked.emit()
assert table.property("clickableRows")
toggle.clicked.emit()
kind = win.findChild(QObject, "recipientFilter")
kind.setProperty("currentIndex", 3)
kind.activated.emit(3)
assert r.listing["matches"] == 1
kind.setProperty("currentIndex", 1)
kind.activated.emit(1)
domain = win.findChild(QObject, "recipientDomain")
domain.setProperty("currentIndex", 1)
domain.activated.emit(1)
assert r.listing["matches"] == 1 and r.listing["rows"][0]["email"] == "Alpha@example.test"
domain.setProperty("currentIndex", 0)
domain.activated.emit(0)
kind.setProperty("currentIndex", 0)
kind.activated.emit(0)
search = win.findChild(QObject, "recipientSearch")
search.setProperty("text", "invalid")
search.accepted.emit()
QTest.qWait(100)
assert r.listing["matches"] == 1
assert win.findChild(QObject, "recipientTable").property("height") >= 90
change = win.findChild(QObject, "changeRecipientsFile")
assert change.property("enabled") and "Change file" in change.property("text")
incoming = t / "replacement.csv"
incoming.write_text("Email\nnew@example.test\nnew@other.example.test\n")
picker = win.findChild(QObject, "recipientPicker")
picker.setProperty("replacing", True)
picker.setProperty("selectedFile", QUrl.fromLocalFile(str(incoming)))
picker.accepted.emit()
assert r.pending["replace"] and r.pending["added"] == 2
confirm = win.findChild(QObject, "confirmImport")
assert confirm.property("text") == "Replace list" and confirm.property("enabled")
confirm.clicked.emit()
for _ in range(300):
    app.processEvents()
    time.sleep(0.01)
    if not r.busy:
        break
assert r.summary["valid"] == 2 and not r.pending and "replaced" in r.message
assert set(row["email"] for row in r.listing["rows"]) == {"new@example.test", "new@other.example.test"}
assert (t / "w" / "Alpha" / "sender_list.csv").read_text() == "Email,Password\nAlpha@example.test,marker\n"
bridge._signed_in = False
bridge.authChanged.emit()
assert not r.listing and not engine._senders.rows
""")
    assert ok and not warnings, warnings


def test_large_imported_file_last_page(tmp_path):
    source = tmp_path / "example.test.csv"
    with source.open("w") as stream:
        stream.write("Email\n")
        stream.writelines(f"user{i}@example.test\n" for i in range(120_001))
    root = tmp_path / "workspace"
    import_file(root / "Campaign", "recipient", source)
    r = RecipientsBridge(lambda: str(root))
    r.refresh()
    assert r.summary["valid"] == 120_001
    assert r.listing["pages"] == 1201
    r.browse("all", "example.test", "user", 1200)
    assert len(r.listing["rows"]) == 1
    assert r.listing["rows"][0]["email"] == "user120000@example.test"


def test_sender_ambiguous_credential_column_is_never_displayed(tmp_path):
    bridge = SendersBridge(lambda: str(tmp_path))
    for suffix, header in (("csv", "Email Password"), ("xlsx", "Email Pwd")):
        folder = tmp_path / suffix
        folder.mkdir()
        path = folder / ("sender_list." + suffix)
        rows = [[header, "Email"], ["synthetic-marker", "sender@example.test"]]
        if suffix == "csv":
            path.write_text("\n".join(",".join(row) for row in rows))
        else:
            book = Workbook()
            for row in rows:
                book.active.append(row)
            book.save(path)
        before = path.read_bytes()
        bridge.refresh()
        bridge.setCampaign(suffix)
        assert bridge.campaign == suffix and bridge.messageIsError
        assert not bridge.rows and not bridge.fileName
        assert "synthetic-marker" not in bridge.message
        assert path.read_bytes() == before

def test_recorded_results_follow_campaign_and_exclude_credentials(tmp_path):
    for name in ("A", "B"):
        folder = tmp_path / name
        folder.mkdir()
        (folder / "sender_list.csv").write_text(
            "Email,Password,20-12,21-12-2026,Notes,Status\n"
            f"{name}@example.test,SECRET,0,BLOCKED,SECRET,SECRET\n")
    bridge = SendersBridge(lambda: str(tmp_path))
    bridge.refresh()
    for name in ("B", "A"):
        bridge.setCampaign(name)
        source = tmp_path / name / "sender_list.csv"
        before = source.read_bytes()
        report = bridge.recordedResults()
        assert [c["title"] for c in report["columns"]] == ["Sender", "20-12", "21-12-2026"]
        assert report["rows"] == [{"email": name + "@example.test", "d2": "0", "d3": "BLOCKED"}]
        assert "SECRET" not in str(report)
        assert source.read_bytes() == before


def test_sender_edit_prefills_and_protects_saved_credentials():
    ok, warnings = load("dashboard", r"""
from PySide6.QtCore import QObject, QMetaObject
from PySide6.QtQuick import QQuickItem
from openpyxl import Workbook, load_workbook
folder = t / "w" / "Shop A"
source = folder / "sender_list.xlsx"
book = Workbook()
book.active.append(["Email", "Password"])
book.active.append(["sender@example.test", "saved-password"])
book.active.append(["other@example.test", "other-password"])
book.save(source)
book.close()
win = engine.rootObjects()[0]
def obj(name):
    item = win.findChild(QObject, name)
    assert item is not None, name
    return item
def open_edit():
    obj("senderTable").act.emit("edit", engine._senders.rows[0])
    QTest.qWait(200)
    assert popup.property("opened")
def close_edit():
    QMetaObject.invokeMethod(popup, "close")
    QTest.qWait(200)
def rows():
    workbook = load_workbook(source)
    values = list(workbook.active.values)
    workbook.close()
    return values
obj("navSenders").clicked.emit()
popup = obj("editSenderPopup")
email = obj("editSenderEmail")
password = obj("editSenderPassword")
save = obj("saveSenderEdit")
eye = password.findChild(QObject, "passwordEye")
assert eye is not None
original = source.read_bytes()
open_edit()
assert email.property("text") == "sender@example.test"
assert not password.property("text") and password.property("placeholderText").startswith("••••")
assert not save.property("enabled") and not password.property("revealed")
eye.clicked.emit()
assert popup.property("confirming") and not password.property("revealed")
assert not password.property("text")
obj("editSenderConfirmPassword").setProperty("text", "test-account-password")
obj("editSenderConfirmPassword").accepted.emit()
assert engine._credentials.unlocked and password.property("text") == "saved-password"
assert password.property("revealed") and not save.property("enabled")
engine._credentials.lock()
assert not password.property("text") and not password.property("revealed")
close_edit()
assert source.read_bytes() == original and not password.property("text")
open_edit()
email.setProperty("text", "updated@example.test")
save.clicked.emit()
QTest.qWait(200)
assert rows()[1] == ("updated@example.test", "saved-password")
open_edit()
assert email.property("text") == "updated@example.test"
password.setProperty("text", "replacement-password")
save.clicked.emit()
QTest.qWait(200)
assert rows()[1:] == [("updated@example.test", "replacement-password"), ("other@example.test", "other-password")]
assert engine._credentials.unlock("test-account-password")
open_edit()
assert password.property("text") == "replacement-password" and not password.property("revealed")
assert not save.property("enabled")
close_edit()
assert not password.property("text") and not password.property("revealed")
""")
    assert ok and not warnings, warnings


def test_guarded_workspace_ui():
    import subprocess
    import sys
    from pathlib import Path
    subprocess.run([sys.executable, "-m", "tests.offline_ui_probe"],
                   cwd=Path(__file__).resolve().parents[2], timeout=60, check=True)
