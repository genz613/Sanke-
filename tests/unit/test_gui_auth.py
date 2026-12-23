"""Automation.exe sign-in gate against the real auth service (in-memory), headless. Synthetic users only."""

import gc
import os

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("fastapi")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

from PySide6.QtCore import QCoreApplication  # noqa: E402

from desktop.app_bridge import AppBridge  # noqa: E402
from desktop.auth_client import AuthClient, AuthError, http_transport  # noqa: E402
from mail_engine.automation.run_control import control  # noqa: E402
from server import security  # noqa: E402
from server.app import Settings, create_app  # noqa: E402
from server.models import User, utcnow  # noqa: E402
from tests.unit.qml_smoke import join_workers, load as load_qml, locked_client, pump, wait_for  # noqa: E402

PW = "correct-horse-battery"


@pytest.fixture(scope="module")
def qapp():
    return QCoreApplication.instance() or QCoreApplication([])


@pytest.fixture
def world(qapp, tmp_path):
    control.reset()
    # file DB: a single shared in-memory SQLite connection is not safe with concurrent threads (crashed the run)
    app = create_app(Settings(f"sqlite+pysqlite:///{tmp_path / 'auth.db'}", "z" * 40))
    with app.state.session_factory() as s:
        s.add(User(email="admin@example.com", full_name="Admin", password_hash=security.hash_password(PW),
                   role="admin", status="approved", approved_at=utcnow()))
        s.commit()
    http = locked_client(app)

    def transport(method, path, body=None, token=None):
        h = {"Authorization": "Bearer " + token} if token else {}
        r = http.request(method, path, json=body, headers=h)
        return r.status_code, r.json()

    def admin(method, path):
        tok = http.post("/auth/login", json={"email": "admin@example.com", "password": PW, "client": "admin"}).json()
        return http.request(method, path, headers={"Authorization": "Bearer " + tok["access_token"]})

    def make_bridge(device="PC-1", recheck_ms=10**7):
        root = tmp_path / "workspace"
        root.mkdir(exist_ok=True)
        return AppBridge(root, tmp_path / "k.key", auth=AuthClient(transport, "automation", device, device),
                         recheck_ms=recheck_ms)

    yield http, admin, make_bridge
    join_workers()
    control.reset()
    app.state.engine.dispose()
    gc.collect()


def approve(http, admin, email="u@example.com"):
    http.post("/auth/register", json={"email": email, "full_name": "U", "password": PW})
    uid = admin("GET", "/admin/users").json()[-1]["id"]
    admin("POST", f"/admin/users/{uid}/approve")
    return uid


def test_nothing_starts_before_sign_in_and_unapproved_user_is_refused(world):
    http, admin, make_bridge = world
    b = make_bridge()
    b.start()
    assert b.state == "idle" and "Sign in first" in b.message
    http.post("/auth/register", json={"email": "u@example.com", "full_name": "U", "password": PW})
    b.signIn("u@example.com", PW)
    assert wait_for(lambda: not b.authBusy and b.authMessage)
    assert not b.signedIn and "waiting for administrator approval" in b.authMessage
    assert not b.authMessageOk                           # a refusal shows as an error


def test_registration_notice_is_not_an_error_and_never_claims_a_duplicate_was_queued(world):
    http, admin, make_bridge = world
    b = make_bridge()
    http.post("/auth/register", json={"email": "u@example.com", "full_name": "U", "password": PW})
    b.register("u@example.com", "U", PW)                 # same address again: the server answers identically
    assert wait_for(lambda: not b.authBusy and b.authMessage)
    assert b.authMessageOk and "If this e-mail is not already registered" in b.authMessage
    assert len(admin("GET", "/admin/users").json()) == 1       # still one pending user, no duplicate

def test_approved_user_signs_in_runs_test_mode_and_signs_out(world):
    http, admin, make_bridge = world
    approve(http, admin)
    b = make_bridge()
    b.signIn("u@example.com", PW)
    assert wait_for(lambda: b.signedIn) and b.userName == "U"
    b.start()
    assert wait_for(lambda: b.state == "running")
    b.signOut()
    assert b.signedIn and "Stop the current run" in b.message                      # refused while running
    b.stop()
    assert wait_for(lambda: b.canStart)
    b.signOut()
    assert not b.signedIn and b.userName == ""


def test_second_computer_is_blocked_with_clear_message(world):
    http, admin, make_bridge = world
    approve(http, admin)
    first, second = make_bridge("PC-1"), make_bridge("PC-2")
    first.signIn("u@example.com", PW)
    assert wait_for(lambda: first.signedIn)
    second.signIn("u@example.com", PW)
    assert wait_for(lambda: not second.authBusy and second.authMessage)
    assert not second.signedIn and "not approved" in second.authMessage
    assert first.signedIn


def test_withdrawn_access_stops_the_run_and_signs_out(world):
    http, admin, make_bridge = world
    uid = approve(http, admin)
    b = make_bridge(recheck_ms=150)
    b.signIn("u@example.com", PW)
    assert wait_for(lambda: b.signedIn)
    b.start()
    assert wait_for(lambda: b.state == "running")
    admin("POST", f"/admin/users/{uid}/remove")                 # emergency revocation: stops at once
    assert wait_for(lambda: not b.signedIn, 6)
    assert "Access was withdrawn" in b.authMessage and not b.accountPaused
    assert wait_for(lambda: b.state in ("stopped", "finished"), 6)


def test_admin_pause_lets_the_run_finish_then_signs_out_with_banner(world):
    http, admin, make_bridge = world
    uid = approve(http, admin)
    b = make_bridge(recheck_ms=150)
    b.signIn("u@example.com", PW)
    assert wait_for(lambda: b.signedIn)
    b.start()
    assert wait_for(lambda: b.state == "running")
    admin("POST", f"/admin/users/{uid}/pause")
    assert wait_for(lambda: "Account Paused by Administrator" in b.message, 6)
    assert b.signedIn and b.state == "running"                        # not stopped: it reaches its own end
    b.stop()                                                          # stands in for the run's safe end
    assert wait_for(lambda: not b.signedIn, 6)
    assert b.accountPaused and b.authMessage == "Account Paused by Administrator" and b.stage == "login"
    snap = admin("GET", f"/admin/users/{uid}/snapshot").json()
    assert snap["user"]["status"] == "paused" and snap["snapshot"] is not None   # results saved first
    b.signIn("u@example.com", PW)                                     # and it cannot sign in again
    assert wait_for(lambda: not b.authBusy)
    assert not b.signedIn and b.accountPaused
    admin("POST", f"/admin/users/{uid}/resume")
    b.signIn("u@example.com", PW)
    assert wait_for(lambda: b.signedIn) and not b.accountPaused


def test_paused_account_cannot_start_and_idle_app_makes_no_calls(world):
    http, admin, make_bridge = world
    uid = approve(http, admin)
    b = make_bridge(recheck_ms=50)
    b.signIn("u@example.com", PW)
    assert wait_for(lambda: b.signedIn)
    calls = []
    real = b._auth._call
    b._auth._call = lambda *a: (calls.append(a[1]), real(*a))[1]
    pump(400)                                                         # idle: the recheck timer stays quiet
    assert calls == []
    admin("POST", f"/admin/users/{uid}/pause")
    b.start()
    assert wait_for(lambda: b.accountPaused)
    assert calls == ["/auth/me"] and b.state == "idle" and not b.signedIn


def test_snapshot_is_sent_once_at_sign_in(world):
    http, admin, make_bridge = world
    uid = approve(http, admin)
    b = make_bridge()
    b.signIn("u@example.com", PW)
    assert wait_for(lambda: b.signedIn)
    assert wait_for(lambda: admin("GET", f"/admin/users/{uid}/snapshot").json()["snapshot"] is not None)
    row = next(u for u in admin("GET", "/admin/users").json() if u["id"] == uid)
    assert row["last_login_at"] and row["last_run_recipients"] == 0


def test_unconfigured_server_blocks_everything(qapp, tmp_path):
    b = AppBridge(tmp_path / "w", tmp_path / "k.key", auth=None)
    b.signIn("u@example.com", PW)
    assert not b.authConfigured and not b.signedIn and "not configured" in b.authMessage
    b.start()
    assert b.state == "idle"


def test_transport_refuses_plain_http_to_remote_hosts():
    with pytest.raises(AuthError):
        http_transport("http://auth.example.com")
    http_transport("https://auth.example.com")
    http_transport("http://localhost:8000")


_EYE_PROBE = """
from PySide6.QtCore import QObject
root = engine.rootObjects()[0]
field = root.findChild(QObject, "passwordField")
eye = field.findChild(QObject, "passwordEye")          # the sign-in field's own eye
assert field is not None and eye is not None
field.setProperty("text", "synthetic-secret")
QTest.qWait(50)
assert field.property("displayText") != "synthetic-secret"          # masked
eye.clicked.emit(); QTest.qWait(50)
assert field.property("revealed") is True and field.property("displayText") == "synthetic-secret"
eye.clicked.emit(); QTest.qWait(50)
assert field.property("displayText") != "synthetic-secret"
"""


@pytest.mark.parametrize("kind", ["automation", "admin"])
def test_sign_in_password_has_a_show_hide_eye(kind):
    ok, warnings = load_qml(kind, _EYE_PROBE)
    assert ok and warnings == []
