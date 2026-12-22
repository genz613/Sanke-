"""Auth service: registration, approval, one-approved-device rule, transfer. In-memory SQLite, synthetic users."""

import gc

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("argon2")
from fastapi.testclient import TestClient  # noqa: E402

from server import security  # noqa: E402
from server.app import Settings, create_app, settings_from_env  # noqa: E402
from server.models import User, utcnow  # noqa: E402

PW = "correct-horse-battery"


def _cleanup(app):
    # Release the DB and collect now, on this thread. Left to the cyclic GC, old apps were finalized on random
    # worker threads during later tests, which crashed the interpreter (access violation) intermittently.
    app.state.engine.dispose()
    gc.collect()
ADMIN = "admin@example.com"


@pytest.fixture
def api():
    app = create_app(Settings(database_url="sqlite+pysqlite:///:memory:", jwt_secret="x" * 40))
    with app.state.session_factory() as s:
        s.add(User(email=ADMIN, full_name="Admin", password_hash=security.hash_password(PW),
                   role="admin", status="approved", approved_at=utcnow()))
        s.commit()
    yield TestClient(app)
    _cleanup(app)


def login(api, email, client="automation", device="PC-1", password=PW):
    return api.post("/auth/login", json={"email": email, "password": password, "client": client,
                                         "device_id": device, "device_name": device})


def hdr(r):
    return {"Authorization": "Bearer " + r.json()["access_token"]}


def code(r):
    return r.json()["detail"]["code"]


@pytest.fixture
def admin_h(api):
    return hdr(login(api, ADMIN, client="admin", device=""))


def register_and_approve(api, admin_h, email="u@example.com"):
    assert api.post("/auth/register", json={"email": email, "full_name": "U", "password": PW}).status_code == 202
    uid = api.get("/admin/users", headers=admin_h).json()[-1]["id"]
    assert api.post(f"/admin/users/{uid}/approve", headers=admin_h).status_code == 200
    return uid


def test_pending_user_cannot_log_in_until_approved(api, admin_h):
    api.post("/auth/register", json={"email": "u@example.com", "full_name": "U", "password": PW})
    r = login(api, "u@example.com")
    assert r.status_code == 403 and code(r) == "pending_approval"
    uid = api.get("/admin/users?status=pending", headers=admin_h).json()[0]["id"]
    api.post(f"/admin/users/{uid}/approve", headers=admin_h)
    assert login(api, "u@example.com").status_code == 200


def test_register_does_not_reveal_existing_accounts_and_enforces_password_length(api):
    body = {"email": "u@example.com", "full_name": "U", "password": PW}
    assert api.post("/auth/register", json=body).json() == api.post("/auth/register", json=body).json()
    assert api.post("/auth/register", json={**body, "password": "short"}).status_code == 422


def test_unknown_user_and_wrong_password_look_identical(api, admin_h):
    register_and_approve(api, admin_h)
    a = login(api, "nobody@example.com")
    b = login(api, "u@example.com", password="wrong-password-123")
    assert a.status_code == b.status_code == 401 and a.json() == b.json()


def test_first_device_binds_and_second_is_blocked_while_first_keeps_working(api, admin_h):
    register_and_approve(api, admin_h)
    first = login(api, "u@example.com", device="PC-1")
    assert first.status_code == 200
    second = login(api, "u@example.com", device="PC-2")
    assert second.status_code == 403 and code(second) == "device_not_approved"
    assert api.get("/auth/me", headers=hdr(first)).json()["device"] == "PC-1"   # still active
    reqs = api.get("/admin/device-requests", headers=admin_h).json()
    assert len(reqs) == 1 and reqs[0]["device_name"] == "PC-2" and reqs[0]["current_device"] == "PC-1"


def test_repeated_attempts_from_same_new_device_make_one_request(api, admin_h):
    register_and_approve(api, admin_h)
    login(api, "u@example.com", device="PC-1")
    for _ in range(3):
        login(api, "u@example.com", device="PC-2")
    assert len(api.get("/admin/device-requests", headers=admin_h).json()) == 1


def test_approved_transfer_moves_access_and_signs_old_device_out(api, admin_h):
    register_and_approve(api, admin_h)
    old = login(api, "u@example.com", device="PC-1")
    login(api, "u@example.com", device="PC-2")
    rid = api.get("/admin/device-requests", headers=admin_h).json()[0]["id"]
    assert api.post(f"/admin/device-requests/{rid}/approve", headers=admin_h).status_code == 200
    assert api.get("/auth/me", headers=hdr(old)).status_code == 401              # old session revoked
    assert login(api, "u@example.com", device="PC-1").status_code == 403         # old PC now the blocked one
    assert login(api, "u@example.com", device="PC-2").status_code == 200
    assert api.post(f"/admin/device-requests/{rid}/approve", headers=admin_h).status_code == 409


def test_denied_transfer_leaves_original_device_untouched(api, admin_h):
    register_and_approve(api, admin_h)
    old = login(api, "u@example.com", device="PC-1")
    login(api, "u@example.com", device="PC-2")
    rid = api.get("/admin/device-requests", headers=admin_h).json()[0]["id"]
    api.post(f"/admin/device-requests/{rid}/deny", headers=admin_h)
    assert api.get("/auth/me", headers=hdr(old)).status_code == 200
    assert login(api, "u@example.com", device="PC-2").status_code == 403


def test_token_audiences_are_separate_and_roles_enforced(api, admin_h):
    register_and_approve(api, admin_h)
    user = login(api, "u@example.com")
    assert api.get("/admin/users", headers=hdr(user)).status_code == 401          # wrong audience
    assert api.get("/auth/me", headers=admin_h).status_code == 401
    assert api.get("/admin/users").status_code == 401                              # no token
    assert login(api, ADMIN).status_code == 403                                    # admins use Admin.exe
    assert login(api, "u@example.com", client="admin", device="").status_code == 403


def test_remove_is_emergency_revocation_and_reinstate_restores(api, admin_h):
    uid = register_and_approve(api, admin_h)
    tok = login(api, "u@example.com")
    assert api.post(f"/admin/users/{uid}/remove", headers=admin_h).json()["status"] == "removed"
    assert api.get("/auth/me", headers=hdr(tok)).status_code == 401              # every session ends at once
    assert api.get("/auth/status", headers=hdr(tok)).status_code == 401
    assert code(login(api, "u@example.com")) == "removed"
    api.post(f"/admin/users/{uid}/reinstate", headers=admin_h)
    assert login(api, "u@example.com").status_code == 200


def test_pause_keeps_the_running_session_but_blocks_logins_and_new_work(api, admin_h):
    uid = register_and_approve(api, admin_h)
    tok = hdr(login(api, "u@example.com"))
    assert api.post(f"/admin/users/{uid}/pause", headers=admin_h).json()["status"] == "paused"
    assert api.get("/auth/status", headers=tok).json() == {"status": "paused"}      # the run can ask, and finish
    r = api.get("/auth/me", headers=tok)
    assert r.status_code == 403 and code(r) == "account_paused"                   # but nothing new is allowed
    assert api.post("/stats/snapshot", json=SNAP, headers=tok).status_code == 200  # its results can still be saved
    r = login(api, "u@example.com")
    assert r.status_code == 403 and code(r) == "account_paused"
    assert r.json()["detail"]["message"] == "Account Paused by Administrator"
    assert api.post(f"/admin/users/{uid}/pause", headers=admin_h).status_code == 409
    assert api.post(f"/admin/users/{uid}/resume", headers=admin_h).json()["status"] == "approved"
    assert api.get("/auth/me", headers=tok).status_code == 200                    # same session works again
    assert api.post(f"/admin/users/{uid}/resume", headers=admin_h).status_code == 409


def test_revoke_device_lets_next_login_bind_a_new_computer(api, admin_h):
    uid = register_and_approve(api, admin_h)
    tok = login(api, "u@example.com", device="PC-1")
    api.post(f"/admin/users/{uid}/revoke-device", headers=admin_h)
    assert api.get("/auth/me", headers=hdr(tok)).status_code == 401
    assert login(api, "u@example.com", device="PC-9").status_code == 200


def test_lockout_after_repeated_failures(api, admin_h):
    register_and_approve(api, admin_h)
    for _ in range(5):
        assert login(api, "u@example.com", password="wrong-password-123").status_code == 401
    r = login(api, "u@example.com")                                               # correct password, but locked
    assert r.status_code == 429 and code(r) == "locked"


def test_reject_and_audit_trail(api, admin_h):
    api.post("/auth/register", json={"email": "u@example.com", "full_name": "U", "password": PW})
    uid = api.get("/admin/users", headers=admin_h).json()[0]["id"]
    api.post(f"/admin/users/{uid}/reject", headers=admin_h)
    assert code(login(api, "u@example.com")) == "rejected"
    actions = [a["action"] for a in api.get("/admin/audit", headers=admin_h).json()]
    assert "register" in actions and "reject" in actions


def test_manual_binding_mode_requires_admin_to_approve_even_first_device():
    app = create_app(Settings("sqlite+pysqlite:///:memory:", "y" * 40, auto_bind_first_device=False))
    with app.state.session_factory() as s:
        s.add(User(email=ADMIN, full_name="A", password_hash=security.hash_password(PW),
                   role="admin", status="approved"))
        s.commit()
    api = TestClient(app)
    try:
        h = hdr(login(api, ADMIN, client="admin", device=""))
        register_and_approve(api, h)
        assert code(login(api, "u@example.com")) == "device_not_approved"
        rid = api.get("/admin/device-requests", headers=h).json()[0]["id"]
        api.post(f"/admin/device-requests/{rid}/approve", headers=h)
        assert login(api, "u@example.com").status_code == 200
    finally:
        _cleanup(app)


def test_settings_refuse_weak_secret(monkeypatch):
    monkeypatch.setenv("AUTH_JWT_SECRET", "short")
    with pytest.raises(RuntimeError):
        settings_from_env()


# ------------------------------------------------------------------ login-time snapshot and admin dashboard
SNAP = {"generated_at": "2026-12-19T10:00:00+05:30",
        "totals": {"sender_ids": 2, "recipients": 50, "last_run_recipients": 20, "today_last_run_recipients": 20,
                   "blocked": 1},
        "senders": [{"campaign": "Campaign 1", "email": "s1@example.test", "status": "blocked",
                     "last_run_recipients": 10, "today_recipients": 10, "month_recipients": 40,
                     "failure_reason": "Blocked by Outlook", "last_activity": "2026-12-19 09:58"},
                    {"email": "s2@example.test", "status": "ready"}]}


def _approved_user(api, email="stats.user@example.com", device="PC-1"):
    api.post("/auth/register", json={"email": email, "full_name": "Synthetic", "password": PW})
    admin = {"Authorization": "Bearer " + login(api, ADMIN, "admin").json()["access_token"]}
    uid = next(u["id"] for u in api.get("/admin/users", headers=admin).json() if u["email"] == email)
    api.post(f"/admin/users/{uid}/approve", headers=admin)
    return admin, {"Authorization": "Bearer " + login(api, email, device=device).json()["access_token"]}


def test_snapshot_replaces_the_previous_one_and_admin_reads_it(api):
    admin, user = _approved_user(api)
    assert api.post("/stats/snapshot", json=SNAP, headers=user).json() == {"status": "stored"}
    newer = {**SNAP, "totals": {**SNAP["totals"], "last_run_recipients": 7}}
    api.post("/stats/snapshot", json=newer, headers=user)
    row = next(u for u in api.get("/admin/users", headers=admin).json() if u["email"] == "stats.user@example.com")
    assert row["last_run_recipients"] == 7 and row["last_login_at"] and row["snapshot_at"]
    detail = api.get(f"/admin/users/{row['id']}/snapshot", headers=admin).json()
    assert detail["snapshot"]["totals"]["last_run_recipients"] == 7
    assert detail["snapshot"]["senders"][0]["email"] == "s1@example.test"
    assert detail["snapshot"]["senders"][0]["failure_reason"] == "Blocked by Outlook"


def test_user_without_snapshot_shows_none(api):
    admin, _ = _approved_user(api)
    row = next(u for u in api.get("/admin/users", headers=admin).json() if u["email"] == "stats.user@example.com")
    assert row["last_run_recipients"] is None
    assert api.get(f"/admin/users/{row['id']}/snapshot", headers=admin).json()["snapshot"] is None


@pytest.mark.parametrize("bad", [
    {"senders": [{"email": "s@example.test", "status": "ready", "password": "pw"}]},        # no password field
    {"senders": [{"email": "s@example.test", "status": "ready", "recipients": ["r@x.test"]}]},
    {"recipients": ["r@example.test"]}, {"subject": "x"}, {"body": "x"},
    {"totals": {"sender_ids": -1}}, {"totals": {"sender_ids": "5"}},
    {"senders": [{"email": "not-an-email", "status": "ready"}]},
    {"senders": [{"email": "s@example.test", "status": "anything"}]},
])
def test_snapshot_refuses_anything_but_counts_and_sender_ids(api, bad):
    _, user = _approved_user(api)
    assert api.post("/stats/snapshot", json={**SNAP, **bad}, headers=user).status_code == 422


def test_snapshot_and_admin_endpoints_check_the_audience(api):
    admin, user = _approved_user(api)
    assert api.post("/stats/snapshot", json=SNAP).status_code == 401
    assert api.post("/stats/snapshot", json=SNAP, headers=admin).status_code == 401   # admin token: wrong audience
    for path in ("/admin/summary", "/admin/users", "/admin/users/1/snapshot"):
        assert api.get(path, headers=user).status_code == 401                     # user token: wrong audience
        assert api.get(path).status_code == 401


def test_summary_counts_and_active_today(api, admin_h):
    a = register_and_approve(api, admin_h, "a@example.com")
    b = register_and_approve(api, admin_h, "b@example.com")
    c = register_and_approve(api, admin_h, "c@example.com")
    api.post("/auth/register", json={"email": "p@example.com", "full_name": "P", "password": PW})
    login(api, "a@example.com")
    api.post(f"/admin/users/{b}/pause", headers=admin_h)
    api.post(f"/admin/users/{c}/remove", headers=admin_h)
    got = api.get("/admin/summary?tz_offset_minutes=330", headers=admin_h).json()
    assert got == {"approved": 1, "pending": 1, "paused": 1, "removed": 1, "blocked": 1, "active_today": 1}
    assert [u["email"] for u in api.get("/admin/users?status=removed", headers=admin_h).json()] == ["c@example.com"]
    assert a


def test_confirm_password_for_local_reveal(api, admin_h):
    _, user = _approved_user(api)
    assert api.post("/auth/confirm-password", json={"password": PW}, headers=user).json() == {"status": "confirmed"}
    assert code(api.post("/auth/confirm-password", json={"password": "wrong-wrong-wrong"}, headers=user)) == \
        "invalid_credentials"
    for _ in range(5):
        api.post("/auth/confirm-password", json={"password": "wrong-wrong-wrong"}, headers=user)
    assert code(api.post("/auth/confirm-password", json={"password": PW}, headers=user)) == "locked"
    assert api.post("/auth/confirm-password", json={"password": PW}).status_code == 401


def test_old_database_gets_the_new_column_added(tmp_path):
    import sqlite3
    db = tmp_path / "old.db"
    with sqlite3.connect(db) as c:          # a users table as created before last_login_at existed
        c.execute("""CREATE TABLE users (id INTEGER PRIMARY KEY, email VARCHAR(320), full_name VARCHAR(200),
            password_hash VARCHAR(255), role VARCHAR(16), status VARCHAR(16), approved_device_id VARCHAR(128),
            approved_device_name VARCHAR(200), token_version INTEGER, failed_logins INTEGER, locked_until DATETIME,
            created_at DATETIME, approved_at DATETIME, approved_by VARCHAR(320))""")
        c.execute("INSERT INTO users VALUES (1,'old@example.com','Old','h','user','approved',NULL,NULL,0,0,NULL,"
                  "'2026-01-01 00:00:00',NULL,NULL)")
    app = create_app(Settings(database_url=f"sqlite:///{db.as_posix()}", jwt_secret="x" * 40))
    with sqlite3.connect(db) as c:
        assert "last_login_at" in {r[1] for r in c.execute("PRAGMA table_info(users)")}
        assert c.execute("SELECT email FROM users").fetchone() == ("old@example.com",)   # data kept
    create_app(Settings(database_url=f"sqlite:///{db.as_posix()}", jwt_secret="x" * 40)).state.engine.dispose()
    _cleanup(app)


def test_blocked_accounts_keep_their_reason(api, admin_h):
    a = register_and_approve(api, admin_h, "a@example.com")
    api.post("/auth/register", json={"email": "r@example.com", "full_name": "R", "password": PW})
    r = [u for u in api.get("/admin/users", headers=admin_h).json() if u["email"] == "r@example.com"][0]["id"]
    api.post(f"/admin/users/{a}/remove", headers=admin_h, json={"reason": "left the company"})
    api.post(f"/admin/users/{r}/reject", headers=admin_h)
    rows = {u["email"]: u for u in api.get("/admin/users?status=removed", headers=admin_h).json()}
    assert rows["a@example.com"]["blocked_reason"].startswith("Access removed by " + ADMIN)
    assert rows["a@example.com"]["blocked_reason"].endswith(": left the company")
    assert rows["r@example.com"]["blocked_reason"].startswith("Registration rejected by " + ADMIN)
    assert api.get(f"/admin/users/{a}/snapshot", headers=admin_h).json()["user"]["blocked_reason"].endswith("company")
    api.post(f"/admin/users/{a}/reinstate", headers=admin_h)
    assert [u for u in api.get("/admin/users", headers=admin_h).json() if u["id"] == a][0]["blocked_reason"] == ""


def test_pause_all_and_resume_all_touch_only_eligible_accounts_and_are_audited(api, admin_h):
    a = register_and_approve(api, admin_h, "a@example.com")
    b = register_and_approve(api, admin_h, "b@example.com")
    c = register_and_approve(api, admin_h, "c@example.com")
    api.post("/auth/register", json={"email": "p@example.com", "full_name": "P", "password": PW})
    api.post(f"/admin/users/{c}/remove", headers=admin_h)
    running = hdr(login(api, "a@example.com"))
    assert api.post("/admin/users/pause-all", headers=admin_h).json() == {"changed": 2}
    status = {u["email"]: u["status"] for u in api.get("/admin/users", headers=admin_h).json()}
    assert status == {"a@example.com": "paused", "b@example.com": "paused", "c@example.com": "removed",
                      "p@example.com": "pending"}
    # Graceful: the running session stays valid (run finishes), it only learns it is paused.
    assert api.get("/auth/status", headers=running).json() == {"status": "paused"}
    assert code(login(api, "b@example.com")) == "account_paused"
    assert api.post("/admin/users/resume-all", headers=admin_h).json() == {"changed": 2}
    status = {u["email"]: u["status"] for u in api.get("/admin/users", headers=admin_h).json()}
    assert status["a@example.com"] == status["b@example.com"] == "approved" and status["c@example.com"] == "removed"
    actions = [x["action"] for x in api.get("/admin/audit", headers=admin_h).json()]
    assert actions.count("pause_all") == actions.count("resume_all") == 1 and actions.count("pause") == 2
    assert code(api.post("/admin/users/pause-all", headers=running)) in ("wrong_audience", "forbidden", "invalid_token")
    assert a and b
