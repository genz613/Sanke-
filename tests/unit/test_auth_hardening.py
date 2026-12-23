"""Regression tests for the 23 December 2026 QA report (backend). In-memory SQLite, synthetic users."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("argon2")
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select  # noqa: E402

from server import create_admin, security  # noqa: E402
from server.app import Settings, create_app  # noqa: E402
from server.models import AuditLog, User, utcnow  # noqa: E402
from tests.unit.test_auth_server import (  # noqa: E402, F401  (fixtures)
    ADMIN,
    PW,
    SNAP,
    _approved_user,
    _cleanup,
    admin_h,
    api,
    code,
    hdr,
    login,
    register_and_approve,
)

NEW = "a-brand-new-password"


@pytest.fixture
def proxied():
    """The service as it runs on Vercel: the platform sets the client address header."""
    app = create_app(Settings("sqlite+pysqlite:///:memory:", "x" * 40, behind_vercel=True))
    with app.state.session_factory() as s:
        s.add(User(email=ADMIN, full_name="Admin", password_hash=security.hash_password(PW),
                   role="admin", status="approved", approved_at=utcnow()))
        s.commit()
    yield TestClient(app)
    _cleanup(app)


def login_from(client, ip, password=PW, email=ADMIN):
    return client.post("/auth/login", headers={"x-vercel-forwarded-for": ip},
                       json={"email": email, "password": password, "client": "admin"})


def test_admin_status_actions_ignore_injected_parameters(api, admin_h):  # noqa: F811
    api.post("/auth/register", json={"email": "u@example.com", "full_name": "U", "password": PW})
    uid = api.get("/admin/users", headers=admin_h).json()[-1]["id"]
    for query in ("_n=approved&_f=pending&_a=reject", "_n=banana&_f=pending"):
        assert api.post(f"/admin/users/{uid}/pause?{query}", headers=admin_h).status_code == 409
    assert api.get("/admin/users", headers=admin_h).json()[-1]["status"] == "pending"
    assert api.get("/openapi.json").status_code == 404
    routes = [r for r in api.app.routes if r.path.startswith("/admin/users/{user_id}/")]
    assert routes and all({p.name for p in r.dependant.query_params} == set() for r in routes)


def test_a_stranger_cannot_lock_the_owner_out(proxied):
    for _ in range(6):
        last = login_from(proxied, "203.0.113.9", "wrong-password-1")
    assert code(last) == "locked"
    assert login_from(proxied, "198.51.100.4").status_code == 200
    # An IPv6 subscriber cannot get more tries by changing the address inside the same /64.
    for i in range(6):
        last = login_from(proxied, f"2001:db8:0:1::{i + 1}", "wrong-password-1")
    assert code(last) == "locked"


def test_unknown_and_known_addresses_are_limited_alike(proxied):
    def answers(email, ip):
        return [login_from(proxied, ip, "wrong-password-1", email).status_code for _ in range(7)]
    assert answers("nobody@example.com", "203.0.113.1") == answers(ADMIN, "203.0.113.2") == [401] * 5 + [429] * 2


def test_one_address_cannot_try_many_accounts(proxied):
    got = [login_from(proxied, "203.0.113.5", "wrong-password-1", f"u{i}@example.com").status_code for i in range(31)]
    assert got == [401] * 30 + [429]


def test_parallel_guesses_cannot_pass_the_limit(tmp_path):
    app = create_app(Settings(f"sqlite+pysqlite:///{(tmp_path / 'a.db').as_posix()}", "x" * 40))
    client = TestClient(app)
    try:
        with ThreadPoolExecutor(8) as pool:
            got = list(pool.map(lambda _: login(client, "u@example.com", password="wrong-password-1").status_code,
                                range(24)))
        assert got.count(401) == 5 and got.count(429) == 19
    finally:
        _cleanup(app)


def test_registration_is_limited_and_validated(api):  # noqa: F811
    def register(email, name="U"):
        return api.post("/auth/register", json={"email": email, "full_name": name, "password": PW}).status_code
    assert register("a@example.com", "   ") == register("a@example.com", "A\0B") == 422
    assert [register(f"u{i}@example.com") for i in range(11)] == [202] * 10 + [429]


def test_session_can_be_renewed_and_an_expired_one_says_so(api):  # noqa: F811
    _, user = _approved_user(api)
    renewed = api.post("/auth/refresh", headers=user)
    assert api.get("/auth/me", headers=hdr(renewed)).status_code == 200
    assert api.post("/auth/refresh").status_code == 401
    expired = security.make_token("x" * 40, user_id=2, role="user", device_id="PC-1", token_version=0,
                                  audience="automation", ttl_minutes=-5)
    assert code(api.get("/auth/me", headers={"Authorization": "Bearer " + expired})) == "token_expired"


def change(api, old, new, email="u@example.com"):  # noqa: F811
    return api.post("/auth/change-password", json={"email": email, "password": old, "new_password": new})


def test_new_password_works_only_after_an_administrator_approves_it(api):  # noqa: F811
    admin, user = _approved_user(api, "u@example.com")
    assert change(api, "wrong-password-1", NEW).status_code == 401
    assert change(api, PW, PW).status_code == 422 and change(api, PW, "short").status_code == 422
    assert api.get("/admin/password-requests", headers=admin).json() == []

    def waiting():
        return api.get("/admin/password-requests", headers=admin).json()

    def decide(what, req, headers=admin):
        return api.post(f"/admin/users/{req['id']}/{what}-password", headers=headers,
                        json={"requested_at": req["requested_at"]}).status_code
    assert change(api, PW, NEW).json()["status"] == "pending_approval"
    first, = waiting()
    assert set(first) == {"id", "email", "name", "requested_at"}                      # never the password or its hash
    assert api.get("/auth/me", headers=user).status_code == 200                       # nothing changed yet
    assert login(api, "u@example.com", password=NEW).status_code == 401
    assert decide("approve", first, user) == 401 and decide("approve", first, {}) == 401      # not by the user
    assert decide("reject", first) == 200 and waiting() == []
    assert login(api, "u@example.com").status_code == 200
    assert login(api, "u@example.com", password=NEW).status_code == 401

    change(api, PW, "another-new-password")
    older, = waiting()
    change(api, PW, NEW)
    assert decide("approve", older) == 409                                            # replaced since the admin looked
    latest, = waiting()
    assert decide("approve", latest) == 200 and decide("approve", latest) == 409
    assert api.get("/auth/me", headers=user).status_code == 401                       # old sessions end
    assert login(api, "u@example.com").status_code == 401
    assert login(api, "u@example.com", password=NEW).status_code == 200
    with api.app.state.session_factory() as s:
        actions = [a.action for a in s.scalars(select(AuditLog))]
    assert {"password_change_requested", "password_change_rejected", "password_change_approved"} <= set(actions)


def test_a_reset_or_removal_drops_the_waiting_password(api, admin_h):  # noqa: F811
    uid = register_and_approve(api, admin_h)
    for action in ("reset-password", "remove"):
        if action == "remove":
            change(api, NEW, PW)
        else:
            change(api, PW, NEW)
        assert len(api.get("/admin/password-requests", headers=admin_h).json()) == 1
        reply = api.post(f"/admin/users/{uid}/{action}", headers=admin_h).json()
        assert api.get("/admin/password-requests", headers=admin_h).json() == []
        if action == "reset-password":
            assert change(api, reply["temporary_password"], NEW).json()["status"] == "changed"


def test_an_administrator_changes_their_own_password_directly(api, admin_h):  # noqa: F811
    assert change(api, PW, NEW, ADMIN).json()["status"] == "changed"
    assert api.get("/admin/users", headers=admin_h).status_code == 401
    assert login(api, ADMIN, "admin", password=NEW).status_code == 200


def test_admin_reset_forces_a_new_password(api, admin_h):  # noqa: F811
    uid = register_and_approve(api, admin_h)
    path = f"/admin/users/{uid}/reset-password"
    assert api.post(path, headers=hdr(login(api, "u@example.com"))).status_code == 401
    temporary = api.post(path, headers=admin_h).json()["temporary_password"]
    assert login(api, "u@example.com").status_code == 401
    assert code(login(api, "u@example.com", password=temporary)) == "password_change_required"
    api.post("/auth/change-password", json={"email": "u@example.com", "password": temporary, "new_password": NEW})
    assert login(api, "u@example.com", password=NEW).status_code == 200
    with api.app.state.session_factory() as s:
        audit = " ".join(f"{a.action} {a.detail}" for a in s.scalars(select(AuditLog)))
    assert "password_reset" in audit and temporary not in audit
    assert api.post("/admin/users/1/reset-password", headers=admin_h).status_code == 404      # not an administrator


def test_admin_recovery_command(tmp_path):
    db = tmp_path / "admin.db"
    url = f"sqlite:///{db.as_posix()}"
    create_admin.create_admin(url, ADMIN, "Admin", PW)
    create_admin.reset_admin(url, ADMIN, NEW)
    with sqlite3.connect(db) as c:
        stored, version = c.execute("SELECT password_hash, token_version FROM users").fetchone()
    assert security.verify_password(NEW, stored) and version == 1
    with pytest.raises(ValueError):
        create_admin.reset_admin(url, "nobody@example.com", NEW)


def test_older_snapshot_is_ignored_and_a_fast_clock_does_not_block_later_ones(api):  # noqa: F811
    admin, user = _approved_user(api)
    now = datetime.now(timezone.utc)

    def send(at, recipients):
        body = {**SNAP, "generated_at": at, "totals": {**SNAP["totals"], "last_run_recipients": recipients}}
        return api.post("/stats/snapshot", json=body, headers=user)

    def shown():
        return api.get("/admin/users", headers=admin).json()[-1]["last_run_recipients"]
    assert send((now - timedelta(minutes=5)).isoformat(), 120).json() == {"status": "stored"}
    assert send((now - timedelta(hours=5)).isoformat(), 20).json() == {"status": "ignored_older"} and shown() == 120
    assert send("2026-12-19T10:00:00", 1).status_code == 422                                  # no time zone
    send((now + timedelta(days=400)).isoformat(), 130)
    send((datetime.now(timezone.utc) + timedelta(seconds=1)).isoformat(), 140)
    assert shown() == 140
