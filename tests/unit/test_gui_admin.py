"""Admin.exe bridge and QML against the real auth service (in-memory), headless. Synthetic users only."""

import gc
import os

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("fastapi")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

from PySide6.QtCore import QCoreApplication  # noqa: E402

from desktop.admin_bridge import AdminBridge  # noqa: E402
from desktop.auth_client import AuthClient, AuthError  # noqa: E402
from server import security  # noqa: E402
from server.app import Settings, create_app  # noqa: E402
from server.models import User, utcnow  # noqa: E402
from tests.unit.qml_smoke import load as load_qml, locked_client, pump, wait_for  # noqa: E402

PW = "correct-horse-battery"


@pytest.fixture(scope="module")
def qapp():
    return QCoreApplication.instance() or QCoreApplication([])


@pytest.fixture
def world(qapp, tmp_path):
    # file DB: a single shared in-memory SQLite connection is not safe with concurrent threads (crashed the run)
    app = create_app(Settings(f"sqlite+pysqlite:///{tmp_path / 'auth.db'}", "z" * 40))
    with app.state.session_factory() as s:
        s.add(User(email="admin@example.com", full_name="Admin", password_hash=security.hash_password(PW),
                   role="admin", status="approved", approved_at=utcnow()))
        s.commit()
    http = locked_client(app)

    calls = []

    def transport(method, path, body=None, token=None):
        calls.append(path)
        h = {"Authorization": "Bearer " + token} if token else {}
        r = http.request(method, path, json=body, headers=h)
        return r.status_code, r.json()

    bridge = AdminBridge(AuthClient(transport, "admin"))
    bridge.calls = calls
    yield http, bridge
    app.state.engine.dispose()
    gc.collect()


def user_login(http, email="u@example.com", device="PC-1"):
    return http.post("/auth/login", json={"email": email, "password": PW, "client": "automation",
                                          "device_id": device, "device_name": device})


def sign_in(bridge):
    bridge.signIn("admin@example.com", PW)
    assert wait_for(lambda: bridge.signedIn)
    assert wait_for(lambda: not bridge.authBusy)


def settle(bridge):
    assert wait_for(lambda: not bridge.authBusy)


def test_non_admin_cannot_sign_in_and_nothing_loads(world):
    http, bridge = world
    http.post("/auth/register", json={"email": "u@example.com", "full_name": "U", "password": PW})
    bridge.signIn("u@example.com", PW)
    assert wait_for(lambda: not bridge.authBusy and bridge.authMessage)
    assert not bridge.signedIn and bridge.users == []


def test_admin_approves_registration_and_user_can_then_sign_in(world):
    http, bridge = world
    http.post("/auth/register", json={"email": "u@example.com", "full_name": "U", "password": PW})
    sign_in(bridge)
    pending = [u for u in bridge.users if u["status"] == "pending"]
    assert [u["email"] for u in pending] == ["u@example.com"]
    assert user_login(http).status_code == 403
    bridge.approveUser(pending[0]["id"])
    assert wait_for(lambda: bridge.message == "Done.")
    assert bridge.users[0]["status"] == "approved"
    assert user_login(http).status_code == 200


def test_admin_approves_a_password_change(world):
    http, bridge = world
    http.post("/auth/register", json={"email": "u@example.com", "full_name": "U", "password": PW})
    sign_in(bridge)
    bridge.approveUser(bridge.users[0]["id"])
    settle(bridge)
    client = AuthClient(lambda m, p, b=None, t=None: (lambda r: (r.status_code, r.json()))(http.request(m, p, json=b)),
                        device_id="PC-1", device_name="PC-1")
    client.change_password("u@example.com", PW, "a-brand-new-password")
    assert client.notice.startswith("Request sent.") and user_login(http).status_code == 200
    bridge.refresh()
    assert wait_for(lambda: len(bridge.passwordRequests) == 1)
    row = bridge.passwordRequests[0]
    bridge.approvePassword(row["id"], row["requested_at"])
    assert wait_for(lambda: bridge.passwordRequests == [] and not bridge.authBusy)
    assert bridge.message == "u@example.com now signs in with the new password."
    assert user_login(http).status_code == 401
    client.login("u@example.com", "a-brand-new-password")


def test_admin_app_still_loads_from_a_server_without_password_requests(world):
    _, bridge = world
    call = bridge._auth._call
    bridge._auth._call = lambda m, path, *a: ((404, {"detail": "Not Found"}) if "password-requests" in path
                                              else call(m, path, *a))
    sign_in(bridge)
    settle(bridge)
    assert bridge.passwordRequests == [] and bridge.refreshStatus.startswith("Updated")


def test_admin_approves_device_transfer_and_can_remove_and_release(world):
    http, bridge = world
    http.post("/auth/register", json={"email": "u@example.com", "full_name": "U", "password": PW})
    sign_in(bridge)
    uid = bridge.users[0]["id"]
    bridge.approveUser(uid)
    settle(bridge)
    assert user_login(http, device="PC-1").status_code == 200
    assert user_login(http, device="PC-2").status_code == 403
    bridge.refresh()
    assert wait_for(lambda: len(bridge.requests) == 1)
    assert bridge.requests[0]["device_name"] == "PC-2"
    bridge.approveTransfer(bridge.requests[0]["id"])
    assert wait_for(lambda: bridge.requests == [])
    assert user_login(http, device="PC-2").status_code == 200 and user_login(http, device="PC-1").status_code == 403
    bridge.revokeDevice(uid)
    assert wait_for(lambda: bridge.users[0]["device"] is None)
    bridge.removeUser(uid)
    assert wait_for(lambda: bridge.users[0]["status"] == "removed")
    assert bridge.users[0]["status_label"] == "Blocked" and bridge.summary["removed"] == 1
    assert any(a["action"] == "remove" for a in bridge.audit)
    bridge.reinstateUser(uid)
    assert wait_for(lambda: bridge.users[0]["status"] == "approved")


def test_pause_resume_summary_and_user_snapshot(world):
    http, bridge = world
    http.post("/auth/register", json={"email": "u@example.com", "full_name": "Synthetic User", "password": PW})
    http.post("/auth/register", json={"email": "p@example.com", "full_name": "Waiting", "password": PW})
    sign_in(bridge)
    uid = next(u["id"] for u in bridge.users if u["email"] == "u@example.com")
    bridge.approveUser(uid)
    settle(bridge)
    tok = user_login(http).json()["access_token"]
    snap = {"generated_at": "2026-12-19T10:00:00+05:30",
            "totals": {"sender_ids": 2, "recipients": 40, "last_run_recipients": 12, "blocked": 1},
            "senders": [{"campaign": "Campaign 1", "email": "s1@example.test", "status": "blocked",
                         "last_run_recipients": 12, "failure_reason": "Blocked by Outlook"}]}
    assert http.post("/stats/snapshot", json=snap, headers={"Authorization": "Bearer " + tok}).status_code == 200
    bridge.refresh()
    assert wait_for(lambda: bridge.summary.get("active_today") == 1)
    assert bridge.summary == {"approved": 1, "pending": 1, "paused": 0, "removed": 0, "blocked": 0, "active_today": 1}
    row = next(u for u in bridge.users if u["id"] == uid)
    assert (row["name"], row["status_label"], row["last_run"]) == ("Synthetic User", "Approved", "12")
    assert row["last_login"] != "never"
    bridge.openUser(uid)
    assert wait_for(lambda: bridge.detail.get("snapshot") is not None)
    assert bridge.detail["snapshot"]["senders"][0]["email"] == "s1@example.test"
    assert bridge.detail["user"]["email"] == "u@example.com"
    bridge.pauseUser(uid)
    assert wait_for(lambda: bridge.summary.get("paused") == 1)
    assert user_login(http).json()["detail"]["message"] == "Account Paused by Administrator"
    bridge.resumeUser(uid)
    assert wait_for(lambda: bridge.summary.get("paused") == 0)
    assert user_login(http).status_code == 200


def test_sections_search_pending_first_reasons_and_bulk_pause_resume(world):
    http, bridge = world
    for email, name in (("a@example.com", "Alpha"), ("b@example.com", "Bravo"), ("c@example.com", "Charlie"),
                        ("p@example.com", "Pending Person")):
        http.post("/auth/register", json={"email": email, "full_name": name, "password": PW})
    sign_in(bridge)
    ids = {u["email"]: u["id"] for u in bridge.users}
    for e in ("a@example.com", "b@example.com", "c@example.com"):
        bridge.approveUser(ids[e])
        settle(bridge)
    bridge.removeUserWithReason(ids["c@example.com"], "left the company")
    settle(bridge)
    assert [u["email"] for u in bridge.visibleUsers][0] == "p@example.com"          # pending first
    for name, want in (("pending", ["p@example.com"]), ("approved", ["a@example.com", "b@example.com"]),
                       ("blocked", ["c@example.com"]), ("paused", [])):
        bridge.setFilter(name)
        assert [u["email"] for u in bridge.visibleUsers] == want, name
    bridge.setFilter("blocked")
    blocked = bridge.visibleUsers[0]
    assert blocked["status_label"] == "Blocked" and blocked["status_text"].endswith(": left the company")
    bridge.setFilter("all")
    bridge.setSearch("brav")
    assert [u["email"] for u in bridge.visibleUsers] == ["b@example.com"]
    bridge.setSearch("company")                                                      # reason is searchable
    assert [u["email"] for u in bridge.visibleUsers] == ["c@example.com"]
    bridge.setSearch("")
    user_login(http, "a@example.com")
    bridge.refresh()
    settle(bridge)
    bridge.setFilter("active")                                                       # signed in today
    assert [u["email"] for u in bridge.visibleUsers] == ["a@example.com"]
    bridge.setFilter("all")
    bridge.pauseAll()
    assert wait_for(lambda: bridge.summary.get("paused") == 2)
    assert bridge.message.startswith("Paused 2 user(s)")
    assert {u["email"]: u["status"] for u in bridge.users}["c@example.com"] == "removed"
    bridge.resumeAll()
    assert wait_for(lambda: bridge.summary.get("paused") == 0 and bridge.summary.get("approved") == 2)
    assert bridge.message == "Resumed 2 paused user(s)."
    actions = [a["action"] for a in bridge.audit]
    assert "pause_all" in actions and "resume_all" in actions
    assert bridge.summary["blocked"] == 1 and bridge.summary["pending"] == 1


def test_admin_makes_no_calls_on_its_own(world):
    http, bridge = world
    sign_in(bridge)
    before = len(bridge.calls)
    pump(1500)                                            # no timer: nothing is fetched until the admin asks
    assert len(bridge.calls) == before
    bridge.refresh()
    settle(bridge)
    assert len(bridge.calls) == before + 5               # users, devices, audit, summary, password requests


def test_expired_admin_session_returns_to_sign_in(world):
    http, bridge = world
    sign_in(bridge)
    bridge._auth._token = "garbage"
    bridge.refresh()
    assert wait_for(lambda: not bridge.signedIn)
    assert bridge.authMessage


def test_admin_qml_loads_without_errors():
    ok, warnings = load_qml("admin")
    assert ok and not warnings, warnings


def test_unconfigured_server_blocks_sign_in():
    b = AdminBridge(None)
    b.signIn("a@example.com", PW)
    assert not b.authConfigured and "not configured" in b.authMessage

def test_admin_app_does_not_import_the_engine():
    """Admin.exe is built without mail_engine/selenium; importing either would crash it at launch."""
    import subprocess
    import sys
    code = "import sys, desktop.admin_app; bad = [m for m in ('mail_engine', 'selenium') if m in sys.modules]; sys.exit(1 if bad else 0)"
    root = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
    assert subprocess.run([sys.executable, "-c", code], cwd=root).returncode == 0


def test_cancel_on_a_confirmation_never_runs_the_action():
    # Seen in the real exe: with standardButtons, Cancel still ran Pause All / Resume All.
    probe = ("from PySide6.QtCore import QMetaObject, Q_ARG, QObject\n"
             "from PySide6.QtTest import QTest\n"
             "root = engine.rootObjects()[0]\n"
             "QMetaObject.invokeMethod(root, 'ask', Q_ARG('QVariant', 'pauseAll'), Q_ARG('QVariant', 0),\n"
             "                         Q_ARG('QVariant', 'Pause all?'), Q_ARG('QVariant', False))\n"
             "QTest.qWait(200)\n"
             "QMetaObject.invokeMethod(root.findChild(QObject, 'confirmCancel'), 'click')\n"
             "QTest.qWait(200)\n"
             "assert bridge.authMessage == '', bridge.authMessage\n"
             "QMetaObject.invokeMethod(root, 'ask', Q_ARG('QVariant', 'pauseAll'), Q_ARG('QVariant', 0),\n"
             "                         Q_ARG('QVariant', 'Pause all?'), Q_ARG('QVariant', False))\n"
             "QTest.qWait(200)\n"
             "QMetaObject.invokeMethod(root.findChild(QObject, 'confirmOk'), 'click')\n"
             "QTest.qWait(200)\n"
             "assert 'not configured' in bridge.authMessage, bridge.authMessage\n")
    ok, warnings = load_qml("admin", probe)
    assert ok and not warnings, warnings


def test_failed_change_password_names_the_cause_and_does_not_stay_on_the_sign_in_form():
    """An older server answers 404 without a code. The window used to show only "Request failed."."""
    probe = ("from PySide6.QtCore import QObject, QMetaObject\n"
             "from desktop.auth_client import AuthClient\n"
             "bridge._auth = AuthClient(lambda *a: (404, {'detail': 'Not Found'}), 'admin')\n"
             "root = engine.rootObjects()[0]\n"
             "text, toggle = (root.findChild(QObject, n) for n in ('authMessage', 'changePasswordToggle'))\n"
             "QMetaObject.invokeMethod(toggle, 'click')\n"
             "bridge.changePassword('a@example.test', 'old', 'new-password')\n"
             "QTest.qWait(400)\n"
             "assert text.property('visible') and 'backend must be updated' in text.property('text')\n"
             "QMetaObject.invokeMethod(toggle, 'click')\n"
             "QTest.qWait(100)\n"
             "assert not text.property('visible')\n")
    ok, warnings = load_qml("admin", probe)
    assert ok and not warnings, warnings


@pytest.mark.parametrize("status, words", [(500, "server had a problem (error 500)"), (418, "error 418")])
def test_errors_without_a_code_show_the_status(status, words):
    with pytest.raises(AuthError) as caught:
        AuthClient(lambda *a: (status, {}), "admin").login("a@example.test", PW)
    assert words in str(caught.value)
