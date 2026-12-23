"""Automation.exe entry point (user desktop app). Run: python -m desktop.automation_app"""

import os
import sys

os.environ.setdefault("QT_QUICK_CONTROLS_STYLE", "Basic")
if __name__ == "__main__":
    os.environ["PYTHON_DOTENV_DISABLED"] = "1"
    if not getattr(sys, "frozen", False):
        from engine_location import use_live_runtime
        use_live_runtime()

import shiboken6
from PySide6.QtCore import QUrl
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlApplicationEngine

from desktop.app_bridge import AppBridge
from desktop.auth_client import AuthClient, AuthError, device_identity, http_transport
from desktop.common import QML_DIR, force_light, project_root, read_auth_url
from desktop.credential_bridge import CredentialBridge
from desktop.list_campaign import ListCampaign
from desktop.recipients_bridge import RecipientsBridge
from desktop.reports_bridge import ReportsBridge
from desktop.schedules_bridge import SchedulesBridge, schedule_key
from desktop.senders_bridge import SendersBridge
from desktop.workspace_setup import WorkspaceLocator


def build_auth(root):
    url = read_auth_url(root)
    if not url:
        return None
    try:
        device_id, device_name = device_identity(root / "config")
        return AuthClient(http_transport(url), "automation", device_id, device_name)
    except AuthError as exc:
        print("Auth disabled:", exc, file=sys.stderr)
        return None


def create_engine(bridge, *, schedule_path=None):
    from mail_engine import config as engine_settings

    engine = QQmlApplicationEngine()
    engine.warnings.connect(lambda ws: [print("QML:", w.toString(), file=sys.__stderr__) for w in ws])
    # Reports read the signed-in user's workspace only; before the dashboard there is nothing to show.
    signed_in_root = lambda: bridge.workspaceRoot if bridge.stage == "dashboard" else ""  # noqa: E731
    selection = ListCampaign(signed_in_root)
    engine._senders = SendersBridge(signed_in_root, engine_idle=lambda: bridge.canStart, selection=selection)
    engine._recipients = RecipientsBridge(signed_in_root, selection=selection, background=True)
    bridge.authChanged.connect(selection.clear)

    def apply_schedule(folders):
        # The engine loads YAML at import time. Refresh its in-memory mapping after a successful save.
        engine_settings.FOLDERS_CONFIG = {
            folder: {day: engine_settings.schedule_limits(limits) for day, limits in days.items()}
            for folder, days in folders.items()
        }

    engine._schedules = SchedulesBridge(
        schedule_path if schedule_path is not None else engine_settings._SCHEDULES_PATH,
        authorized=lambda: bridge.stage == "dashboard",
        idle=lambda: bridge.canStart and not bridge.checkRunning,
        folder_provider=lambda: schedule_key(bridge.schedule_campaign),
        on_saved=apply_schedule if schedule_path is None else None,
    )
    bridge.authChanged.connect(engine._schedules.clear)

    def remember_setup():
        if bridge.setupCampaign:
            selection.preferred = bridge.setupCampaign

    bridge.setupChanged.connect(remember_setup)

    def confirm(password):                       # re-authentication before a sender password is shown
        if bridge._auth is None:
            raise AuthError("not_configured", "The authorization server is not configured on this computer.")
        bridge._auth.post("/auth/confirm-password", {"password": password})
    engine._credentials = CredentialBridge(signed_in_root, confirm)
    bridge.authChanged.connect(engine._credentials.lock)          # any sign-in change closes access
    engine._reports = ReportsBridge(signed_in_root, report_unlocked=lambda: engine._credentials.unlocked,
                                    engine_idle=lambda: bridge.canStart, background=True)
    engine.rootContext().setContextProperty("app", bridge)
    engine.rootContext().setContextProperty("reports", engine._reports)
    engine.rootContext().setContextProperty("senders", engine._senders)
    engine.rootContext().setContextProperty("recipients", engine._recipients)
    engine.rootContext().setContextProperty("credentials", engine._credentials)
    engine.rootContext().setContextProperty("schedules", engine._schedules)
    engine.load(QUrl.fromLocalFile(str(QML_DIR / "Main.qml")))
    return engine


def create_application():
    app = QGuiApplication(["Automation"])
    force_light(app)
    return app


def create_bridge(root):
    config = root / "config"
    # Always opens in test mode. Live mode is a deliberate switch, and Start then needs a verified consent record.
    return AppBridge(root / "workspace", config / "consent.key", allow_live=True,
                     auth=build_auth(root), locator=WorkspaceLocator(config / "workspace.json"))


def main():
    app = create_application()
    bridge = create_bridge(project_root())
    engine = create_engine(bridge)
    try:
        return app.exec() if engine.rootObjects() else 1
    finally:
        shiboken6.delete(engine)


if __name__ == "__main__":
    sys.exit(main())
