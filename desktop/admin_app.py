"""Admin.exe entry point. Run: python -m desktop.admin_app"""

import os
import sys

os.environ.setdefault("QT_QUICK_CONTROLS_STYLE", "Basic")

import shiboken6
from PySide6.QtCore import QUrl
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlApplicationEngine

from desktop.admin_bridge import AdminBridge
from desktop.auth_client import AuthClient, AuthError, http_transport
from desktop.common import QML_DIR, force_light, project_root, read_auth_url


def build_auth(root):
    url = read_auth_url(root)
    if not url:
        return None
    try:
        return AuthClient(http_transport(url), "admin")
    except AuthError as exc:
        print("Auth disabled:", exc, file=sys.stderr)
        return None


def create_engine(bridge):
    engine = QQmlApplicationEngine()
    engine.warnings.connect(lambda ws: [print("QML:", w.toString(), file=sys.__stderr__) for w in ws])
    engine.rootContext().setContextProperty("app", bridge)
    engine.load(QUrl.fromLocalFile(str(QML_DIR / "AdminMain.qml")))
    return engine


def main(argv=None):
    app = QGuiApplication(argv or sys.argv)
    force_light(app)
    bridge = AdminBridge(build_auth(project_root()))
    engine = create_engine(bridge)
    if not engine.rootObjects():
        return 1
    code = app.exec()
    shiboken6.delete(engine)          # tear the UI down before the bridge it references is freed
    return code


if __name__ == "__main__":
    sys.exit(main())
