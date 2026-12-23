"""Run as a standalone subprocess from the repository root with python -m tests.offline_ui_probe."""
import os
import sys
import tempfile
import runpy
from pathlib import Path

def probe(app,b,e,w):
    from PySide6.QtCore import QTimer,QObject,QMetaObject,Q_ARG
    from tests.unit.qml_smoke import wait_for
    from desktop.engine_controller import StartRefused
    import socket,subprocess,importlib
    os.environ['AUTOMATION_ALLOW_LIVE']='1'
    b.signIn("tester@example.test","SyntheticOnly!")
    assert wait_for(lambda:b.signedIn)
    assert b.stage == "setup"
    from desktop.workspace_manager import WorkspaceManager
    from desktop.workspace_setup import import_file
    from openpyxl import Workbook
    root = Path(b.workspaceRoot)
    b.renameSetupCampaign("Alpha")
    WorkspaceManager(root).create("Beta")
    for name in ("Alpha", "Beta"):
        sender = root.parent / (name + ".xlsx")
        book = Workbook()
        book.active.append(["Email", "Password", "21-12"])
        book.active.append([name + "@example.test", "synthetic-only", 12])
        book.save(sender)
        original = sender.read_bytes()
        files = {"sender": sender}
        for kind, ext, content in [
            ("recipient", ".csv", f"Email\n{name}@demo.example.test\ninvalid\n{name}@demo.example.test\n"),
            ("body", ".md", "Synthetic"), ("subject", ".txt", "Synthetic")
        ]:
            src = root.parent / (name + ext)
            src.write_text(content)
            files[kind] = src
        for kind, src in files.items():
            if name == "Alpha":
                b.importFiles(kind, [src.as_uri()])
            else:
                import_file(root / name, kind, src)
        assert (root / name / "sender_list.xlsx").read_bytes() == original
    b.finishSetup()
    assert b.stage == "dashboard", b.setupMessage
    assert not b._browser_test
    assert QMetaObject.invokeMethod(b, "setMode", Q_ARG(str,"live"))
    assert not b.liveAllowed and b.mode=="test"
    b.start()
    assert wait_for(lambda: "disabled" in b.message) and b.state=="idle"
    b._sync_snapshot()
    b._recheck_tick()
    assert not b._synced and not b._checking
    for call in (b._engine.start,lambda:b._engine.start(retry_verified=True),b._engine._runner):
        try: call()
        except StartRefused: pass
        else: raise AssertionError("Runner allowed")
    QMetaObject.invokeMethod(b,"startOutlookCheck",Q_ARG(str,"a@example.test"),Q_ARG(str,"synthetic"),Q_ARG(bool,True))
    assert "disabled" in b.checkMessage and not b.checkRunning
    for mod in ("mail_engine.cli","desktop.outlook_check","selenium","smtplib","mail_engine.automation.sender_worker"):
        try: importlib.import_module(mod)
        except ImportError: pass
        else: raise AssertionError(mod)
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=1) as pool:
        assert isinstance(pool.submit(socket.socket).exception(), PermissionError)
        assert isinstance(pool.submit(b._engine.start).exception(), StartRefused)
    for call in (socket.socket,lambda:subprocess.run(["invalid-offline-probe"])):
        try: call()
        except PermissionError: pass
        else: raise AssertionError("external path allowed")
    w.findChild(QObject,"navSenders").clicked.emit()
    e._senders.setCampaign("Beta")
    assert e._senders.rows[0]["email"]=="Beta@example.test"
    w.findChild(QObject, "senderReport").clicked.emit()
    results = e._senders.recordedResults()
    assert results["rows"] == [{"email": "Beta@example.test", "d2": "12"}]
    assert "synthetic-only" not in str(results)
    assert (root / "Beta" / "sender_list.xlsx").read_bytes() == original
    QMetaObject.invokeMethod(w.findChild(QObject,"recordedResults"),"close")
    w.findChild(QObject,"navRecipients").clicked.emit()
    r=e._recipients
    assert wait_for(lambda:not r.busy) and r.campaign=="Beta" and r.summary["duplicates"]==1
    r.setCampaign("Alpha")
    assert wait_for(lambda:not r.busy) and r.listing["rows"][0]["email"]=="Alpha@demo.example.test"
    b.signOut()
    assert not r.listing
    QTimer.singleShot(100,w.close)
    QTimer.singleShot(3000,lambda:app.exit(2))

if __name__=="__main__":
    if not __debug__: raise RuntimeError("Assertions required")
    os.environ.update(AUTOMATION_ALLOW_LIVE="1",QT_QPA_PLATFORM="offscreen",QT_QUICK_BACKEND="software")
    sys.argv.append("--browser-test")
    launch=runpy.run_path("packaging/offline_ui.py")["launch"]
    with tempfile.TemporaryDirectory() as tmp:
        assert launch(Path(tmp),probe)==0
    print("Offline UI checks passed")
