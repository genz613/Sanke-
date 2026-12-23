"""Login -> device check -> workspace detection -> setup wizard -> dashboard, against the real auth
service (file SQLite in tmp). Synthetic users and synthetic files only; nothing is sent."""

import gc
import os

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("fastapi")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QUICK_BACKEND", "software")

from PySide6.QtCore import QCoreApplication, QUrl  # noqa: E402

from desktop.app_bridge import AppBridge  # noqa: E402
from desktop.auth_client import AuthClient  # noqa: E402
from desktop.consent import record_consent  # noqa: E402
from desktop.workspace_setup import WorkspaceLocator  # noqa: E402
from mail_engine.automation.run_control import control  # noqa: E402
from mail_engine.config import config as engine_config  # noqa: E402
from server import security  # noqa: E402
from server.app import Settings, create_app  # noqa: E402
from server.models import User, utcnow  # noqa: E402
from tests.unit.qml_smoke import join_workers, load as load_qml, locked_client, wait_for  # noqa: E402

PW = "correct-horse-battery"
EMAIL = "u@example.com"


@pytest.fixture(scope="module")
def qapp():
    return QCoreApplication.instance() or QCoreApplication([])


@pytest.fixture
def world(qapp, tmp_path):
    control.reset()
    app = create_app(Settings(f"sqlite+pysqlite:///{tmp_path / 'auth.db'}", "z" * 40))
    with app.state.session_factory() as s:
        s.add(User(email="admin@example.com", full_name="Admin", password_hash=security.hash_password(PW),
                   role="admin", status="approved", approved_at=utcnow()))
        s.commit()
    http = locked_client(app)

    def transport(method, path, body=None, token=None):
        r = http.request(method, path, json=body, headers={"Authorization": "Bearer " + token} if token else {})
        return r.status_code, r.json()

    def admin(method, path):
        tok = http.post("/auth/login", json={"email": "admin@example.com", "password": PW, "client": "admin"}).json()
        return http.request(method, path, headers={"Authorization": "Bearer " + tok["access_token"]})

    http.post("/auth/register", json={"email": EMAIL, "full_name": "U", "password": PW})
    uid = admin("GET", "/admin/users").json()[-1]["id"]
    admin("POST", f"/admin/users/{uid}/approve")

    d, c = tmp_path / "D" / "BotWorkspace", tmp_path / "Docs" / "BotWorkspace"
    made = []

    def bridge(device="PC-1", candidates=None, allow_live=False):
        loc = WorkspaceLocator(tmp_path / "config" / "workspace.json", candidates or [d, c], allow_temp=True)
        b = AppBridge(tmp_path / "legacy", tmp_path / "k.key", allow_live=allow_live, recheck_ms=10**7,
                      auth=AuthClient(transport, "automation", device, device), locator=loc)
        made.append(b)
        return b

    def sign_in(b):
        b.signIn(EMAIL, PW)
        assert wait_for(lambda: not b.authBusy)

    yield bridge, sign_in, d, c, tmp_path
    for b in made:
        b._engine.stop()
    join_workers()
    engine_config.set_workspace_root(None)
    control.reset()
    app.state.engine.dispose()
    gc.collect()


def src(tmp_path, name, data):
    p = tmp_path / "picked" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    return QUrl.fromLocalFile(str(p)).toString()            # what the QML FileDialog hands over


def complete(b, tmp_path):
    b.importFiles("sender", [src(tmp_path, "s.csv", b"email\nsim@example.test\n")])
    b.importFiles("recipient", [src(tmp_path, "r.csv", b"email\nrcpt@example.test\n")])
    b.importFiles("body", [src(tmp_path, "b1.docx", b"PK\x03\x04syn"), src(tmp_path, "b2.md", b"# syn")])
    b.importFiles("subject", [src(tmp_path, "subj.txt", b"Synthetic\n")])


def test_first_time_setup_then_dashboard_then_repeated_login_skips_wizard(world):
    bridge, sign_in, d, c, tmp = world
    b = bridge()
    assert b.stage == "login"
    sign_in(b)
    assert b.signedIn and b.stage == "setup" and b.setupMode == "first"
    assert b.workspaceRoot == str(d) and (d / "Campaign 1" / "Body").is_dir() and not c.exists()
    assert [s["kind"] for s in b.setupSteps] == ["sender", "recipient", "body", "subject", "attachment"]
    b.finishSetup()                                           # refused while inputs are missing
    assert b.stage == "setup" and b.setupMessageError and "Still missing" in b.setupMessage
    complete(b, tmp)
    assert all(s["present"] for s in b.setupSteps if s["required"])
    b.finishSetup()
    assert b.stage == "dashboard"
    assert (tmp / "config" / "workspace.json").exists()
    assert [w["name"] for w in b.workspaces] == ["Campaign 1"] and b.readyCount == 1

    b.signOut()
    assert b.stage == "login"
    again = bridge()                                          # repeated login / app restart
    sign_in(again)
    assert again.stage == "dashboard" and again.workspaceRoot == str(d)
    assert sorted(p.name for p in d.iterdir() if p.is_dir()) == ["Campaign 1"]   # no duplicate workspace


def test_missing_file_requests_only_that_file(world):
    bridge, sign_in, d, c, tmp = world
    b = bridge()
    sign_in(b)
    complete(b, tmp)
    b.finishSetup()
    (d / "Campaign 1" / "recipient_list.csv").unlink()        # a required file goes missing
    keep = (d / "Campaign 1" / "sender_list.csv").read_bytes()

    nxt = bridge()
    sign_in(nxt)
    assert nxt.stage == "setup" and nxt.setupMode == "missing"
    assert [s["kind"] for s in nxt.setupSteps] == ["recipient"]
    nxt.importFiles("sender", [src(tmp, "s2.csv", b"other")])                   # cannot replace a valid file
    assert nxt.setupMessageError and "not replaced" in nxt.setupMessage
    assert (d / "Campaign 1" / "sender_list.csv").read_bytes() == keep
    nxt.importFiles("recipient", [src(tmp, "r2.xlsx", b"PK\x03\x04syn")])
    nxt.finishSetup()
    assert nxt.stage == "dashboard"


def test_bad_file_is_rejected_with_a_message(world):
    bridge, sign_in, d, c, tmp = world
    b = bridge()
    sign_in(b)
    b.importFiles("body", [src(tmp, "fake.docx", b"plain text")])
    assert b.setupMessageError and "not a valid .docx" in b.setupMessage
    assert not any((d / "Campaign 1" / "Body").iterdir())


def test_d_drive_failure_uses_documents_fallback(world):
    bridge, sign_in, d, c, tmp = world
    blocker = tmp / "Dfile"
    blocker.write_text("not a drive")
    b = bridge(candidates=[blocker / "BotWorkspace", c])
    sign_in(b)
    assert b.stage == "setup" and b.workspaceRoot == str(c)


def test_no_usable_location_keeps_dashboard_locked(world):
    bridge, sign_in, d, c, tmp = world
    blocker = tmp / "f"
    blocker.write_text("x")
    b = bridge(candidates=[blocker / "a", blocker / "b"])
    sign_in(b)
    assert b.stage == "setup" and b.setupCampaign == "" and "could not be prepared" in b.setupMessage
    b.finishSetup()
    assert b.stage == "setup"


def test_unapproved_device_shows_pending_and_never_reaches_workspace(world):
    bridge, sign_in, d, c, tmp = world
    first = bridge("PC-1")
    sign_in(first)                                            # PC-1 becomes the approved computer
    second = bridge("PC-2")
    sign_in(second)
    assert second.stage == "pending" and not second.signedIn and "not approved" in second.authMessage
    second.importFiles("sender", [src(tmp, "s.csv", b"x")])  # ignored outside setup
    second.start()
    assert second.state == "idle"
    second.leavePending()
    assert second.stage == "login" and second.authMessage == ""


def test_production_start_is_blocked_until_auth_and_workspace_are_valid(world, monkeypatch):
    bridge, sign_in, d, c, tmp = world
    b = bridge(allow_live=True)
    b.setMode("live")
    b.start()
    assert b.state == "idle" and "Sign in first" in b.message
    sign_in(b)
    b.start()                                                 # signed in, workspace incomplete
    assert wait_for(lambda: "missing required files" in b.message) and b.state == "idle"
    complete(b, tmp)
    b.finishSetup()
    root = d.with_name("workspace")
    assert b.workspaceRoot == str(root) and [w["name"] for w in b.workspaces] == ["U"]
    assert (root / "sender_list.csv").exists() and (root / "Body/b1.docx").exists()
    assert not (root / "U").exists() and not (root / "Campaign 1").exists()
    calls = []
    monkeypatch.setattr("desktop.outlook_check.require_firefox", lambda: None)
    monkeypatch.setattr("mail_engine.desktop_entry.main", lambda **kwargs: calls.append(kwargs))
    b.start()                                                 # "U" has no sending schedule, so no daily cap either
    assert wait_for(lambda: "no sending schedule" in b.message) and b.state == "idle" and not calls
    monkeypatch.setattr("desktop.app_bridge.schedule_problem", lambda name, day: "")
    b.start()
    assert wait_for(lambda: "no consent record" in b.message) and b.state == "idle" and not calls
    evidence = tmp / "evidence.csv"
    evidence.write_text("synthetic opt-in export")
    record_consent(root, basis="explicit_opt_in", evidence_path=evidence, optout_method="reply STOP",
                   attested_by="Synthetic Tester", recipients_attested=1, key_path=tmp / "k.key")
    b.start()
    assert wait_for(lambda: b.state == "finished")
    assert calls == [{"campaign": "U", "retry_verified": False}]
    (root / "recipient_list.csv").write_text("email\nother@example.test\n")       # not the list consent was given for
    b.start()
    assert wait_for(lambda: "recipient list changed" in b.message) and len(calls) == 1
    (root / "recipient_list.csv").unlink()
    b.start()
    assert wait_for(lambda: b.stage == "setup") and [s["kind"] for s in b.setupSteps] == ["recipient"]
    assert len(calls) == 1


def test_test_mode_runs_after_setup_and_stays_simulated(world):
    bridge, sign_in, d, c, tmp = world
    b = bridge()
    sign_in(b)
    complete(b, tmp)
    b.finishSetup()
    b.start()
    assert wait_for(lambda: b.state in ("running", "finished"))
    assert wait_for(lambda: b.state == "finished", 20)
    assert "[TEST MODE]" in b.logText and "example.test" in b.logText


def test_setup_wizard_qml_loads_without_warnings():
    ok, warnings = load_qml("automation_setup")
    assert ok and warnings == []


def test_dashboard_hands_the_authorized_root_to_the_engine(world):
    bridge, sign_in, d, c, tmp = world
    b = bridge()
    sign_in(b)
    complete(b, tmp)
    b.finishSetup()
    assert b.stage == "dashboard" and engine_config.workspace_root() == str(d)
    engine_config.set_active_folder("Campaign 1")
    assert engine_config.SENDER_EXCEL_PATH == str(d / "Campaign 1" / "sender_list.csv")
    assert engine_config.RECIPIENT_EXCEL_PATH == str(d / "Campaign 1" / "recipient_list.csv")


def test_live_start_refuses_a_temporary_root(world):
    bridge, sign_in, d, c, tmp = world
    b = bridge(allow_live=True)
    sign_in(b)
    complete(b, tmp)
    b.finishSetup()
    b._locator._allow_temp = False                  # production setting; tmp is under %TEMP%
    b.setMode("live")
    b.start()
    assert wait_for(lambda: "temporary folder" in b.message) and b.state == "idle"
