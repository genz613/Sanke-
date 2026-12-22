"""Dedicated offline UI entry point. Never bundle the production CLI or browser modules."""
import os
import shutil
import sys
import tempfile
from pathlib import Path


class OfflineOnly:
    blocked = ("mail_engine.cli", "mail_engine.browser", "mail_engine.automation.sender_worker",
               "mail_engine.sender.sender_manager", "desktop.outlook_check", "selenium", "smtplib")

    def find_spec(self, fullname, path=None, target=None):
        if any(fullname == m or fullname.startswith(m + ".") for m in self.blocked):
            raise ImportError("Offline UI test build")
        return None

    @staticmethod
    def audit(event, args):
        if event.startswith(("socket.", "subprocess.", "os.startfile", "os.spawn", "os.exec",
                             "os.system", "_winapi.CreateProcess", "smtplib.")):
            raise PermissionError("Offline UI test build")


def launch(root, probe=None):
    os.environ.pop("AUTOMATION_ALLOW_LIVE", None)
    os.environ["QML_DISABLE_DISK_CACHE"] = "1"
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TMP", "TEMP"):
        os.environ[key] = str(root)
    tempfile.tempdir = str(root)
    guard = OfflineOnly()
    for name in tuple(sys.modules):
        guard.find_spec(name)
    sys.meta_path.insert(0, guard)
    sys.addaudithook(guard.audit)

    import shiboken6
    from desktop.automation_app import create_engine, create_application
    from desktop.app_bridge import AppBridge, EngineController, StartRefused
    from desktop.auth_client import AuthError
    from PySide6.QtCore import Slot, QStandardPaths

    class LocalAuth:
        user_name = "Offline tester"

        def login(self, email, password):
            if (email, password) != ("tester@example.test", "SyntheticOnly!"):
                raise AuthError("offline", "Use the synthetic test account.")

        def post(self, path, body):
            if path != "/auth/confirm-password":
                raise AuthError("offline", "Offline only")
            self.login("tester@example.test", body.get("password"))
            return {}

        def check(self):
            pass

        def sign_out(self):
            pass

        def register(self, *args, **kwargs):
            raise AuthError("offline", "Registration disabled")

    def refuse(*args, **kwargs):
        raise StartRefused("Offline UI test only. Automation disabled.")

    class OfflineBridge(AppBridge):
        def _build_engine(self):
            return EngineController(runner=refuse, start_guard=refuse)

        def _sync_snapshot(self, then=None):
            pass

        @Slot(str, str, bool, result=bool)
        def startOutlookCheck(self, email, password, owned):
            self._check_message = "Outlook disabled in offline tests."
            self.checkChanged.emit()
            return False

    QStandardPaths.setTestModeEnabled(True)
    app = create_application()
    from desktop.workspace_setup import WorkspaceLocator
    locator = WorkspaceLocator(root / "config/workspace.json", [root / "workspace"], allow_temp=True)
    bridge = OfflineBridge(root / "workspace", root / "test.key", auth=LocalAuth(), allow_live=False,
                           locator=locator)
    from mail_engine import config as engine_settings
    schedule = root / "config/schedules.yaml"
    schedule.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(engine_settings._SCHEDULES_PATH, schedule)
    engine = create_engine(bridge, schedule_path=schedule)
    if not engine.rootObjects():
        return 1
    win = engine.rootObjects()[0]
    win.setTitle("Automation | OFFLINE TEST ONLY")
    try:
        if probe:
            probe(app, bridge, engine, win)
        return app.exec()
    finally:
        shiboken6.delete(engine)


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    with tempfile.TemporaryDirectory(prefix="offline-ui-") as folder:
        sys.exit(launch(Path(folder)))
