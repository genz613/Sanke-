"""Central authentication and device authorization (FastAPI).

Flow: register -> admin approves -> first login from a computer binds that computer
(configurable) -> any other computer is blocked and queued for admin transfer approval
while the approved computer keeps working. Automation.exe and Admin.exe use separate
token audiences. Application login only; unrelated to Outlook sender accounts.
"""

import json
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Annotated

import jwt
from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, EmailStr, Field
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from server import security
from server.models import AuditLog, Base, DeviceRequest, User, UserSnapshot, add_missing_columns, utcnow


@dataclass
class Settings:
    database_url: str
    jwt_secret: str
    token_ttl_minutes: int = 720
    auto_bind_first_device: bool = True
    max_failed_logins: int = 5
    lock_minutes: int = 15


def settings_from_env():
    secret = os.environ.get("AUTH_JWT_SECRET", "")
    if len(secret) < 32:
        raise RuntimeError("AUTH_JWT_SECRET must be set to a random value of at least 32 characters")
    return Settings(
        database_url=os.environ.get("DATABASE_URL", "sqlite:///./auth_dev.db"),
        jwt_secret=secret,
        token_ttl_minutes=int(os.environ.get("AUTH_TOKEN_TTL_MINUTES", "720")),
        auto_bind_first_device=os.environ.get("AUTH_AUTO_BIND_FIRST_DEVICE", "1") == "1")


# ------------------------------------------------------------------ request models
class RegisterIn(BaseModel):
    email: EmailStr
    full_name: str = Field(min_length=1, max_length=200)
    password: str = Field(min_length=security.MIN_PASSWORD, max_length=256)


class LoginIn(BaseModel):
    email: EmailStr
    password: str = Field(max_length=256)
    client: str = Field(pattern="^(automation|admin)$")
    device_id: str = Field(default="", max_length=128)
    device_name: str = Field(default="", max_length=200)


Count = Annotated[int, Field(strict=True, ge=0, le=10_000_000)]
Short = Annotated[str, Field(max_length=120)]
SENDER_STATES = ("new", "ready", "completed", "limit_reached", "blocked", "need_verification", "failed",
                 "paused", "removed")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")       # unknown fields are refused, so nothing else is stored


class SenderSnapshot(_Strict):
    """One sender account: its e-mail ID and counts. There is no field for a password or a recipient."""
    campaign: Short = ""
    email: str = Field(max_length=320, pattern=r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")  # engine's rule
    status: str = Field(pattern="^(" + "|".join(SENDER_STATES) + ")$")
    last_run_recipients: Count = 0
    today_recipients: Count = 0
    month_recipients: Count = 0
    failure_reason: Short = ""
    last_activity: Annotated[str, Field(max_length=32)] = ""


class SnapshotTotals(_Strict):
    sender_ids: Count = 0
    recipients: Count = 0
    today_last_run_recipients: Count = 0
    previous_day_last_run_recipients: Count = 0
    last_run_recipients: Count = 0
    last_run_confirmed: Count = 0
    last_run_unconfirmed: Count = 0
    last_run_failed: Count = 0
    last_run_at: Annotated[str, Field(max_length=32)] = ""
    today_recipients: Count = 0
    month_recipients: Count = 0
    blocked: Count = 0
    limit_reached: Count = 0
    other_problems: Count = 0


class SnapshotIn(_Strict):
    generated_at: datetime
    totals: SnapshotTotals
    senders: list[SenderSnapshot] = Field(default_factory=list, max_length=5000)


class ConfirmIn(BaseModel):
    password: str = Field(max_length=256)


class ReasonIn(BaseModel):
    reason: str = Field(default="", max_length=300)


PAUSED_MESSAGE = "Account Paused by Administrator"
REMOVED = ("removed", "suspended", "rejected")       # everything the admin dashboard counts as Blocked
BLOCK_ACTIONS = ("remove", "reject")                  # audit actions that put an account in REMOVED


def _aware(dt):
    return dt if dt is None or dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _refuse(status, code, message):
    return HTTPException(status, {"code": code, "message": message})


def create_app(settings):
    kw = {}
    if settings.database_url.startswith("sqlite") and ":memory:" in settings.database_url:
        kw = {"connect_args": {"check_same_thread": False}, "poolclass": StaticPool}
    engine = create_engine(settings.database_url, **kw)
    Base.metadata.create_all(engine)
    add_missing_columns(engine)
    Session_ = sessionmaker(engine, expire_on_commit=False)
    bearer = HTTPBearer(auto_error=False)
    app = FastAPI(title="Outlook Automation auth service", docs_url=None, redoc_url=None)
    app.state.session_factory = Session_
    app.state.engine = engine
    app.state.settings = settings

    def db():
        with Session_() as session:
            yield session

    def audit(session, actor, action, target="", detail=""):
        session.add(AuditLog(actor=actor, action=action, target=target, detail=detail))

    def authenticate(audience, allow_paused=False):
        def dep(cred: HTTPAuthorizationCredentials | None = Depends(bearer), session: Session = Depends(db)):
            if cred is None:
                raise _refuse(401, "missing_token", "Sign in required.")
            try:
                claims = security.read_token(settings.jwt_secret, cred.credentials, audience)
            except jwt.PyJWTError:
                raise _refuse(401, "invalid_token", "Session expired or invalid.")
            user = session.get(User, int(claims["sub"]))
            if user is None or user.token_version != claims["tv"] or user.status not in ("approved", "paused"):
                raise _refuse(401, "invalid_token", "Session expired or invalid.")
            if user.status == "paused" and not allow_paused:
                # Normal administrative pause: the session stays valid so a running automation can finish.
                raise _refuse(403, "account_paused", PAUSED_MESSAGE)
            if audience == "automation" and (not claims["dev"] or claims["dev"] != user.approved_device_id):
                raise _refuse(403, "device_not_approved", "This computer is no longer approved for the account.")
            if audience == "admin" and user.role != "admin":
                raise _refuse(403, "not_admin", "Administrator access required.")
            return user
        return dep

    current_user = authenticate("automation")
    current_user_even_paused = authenticate("automation", allow_paused=True)
    current_admin = authenticate("admin")

    # ---------------------------------------------------------------- public API
    @app.post("/auth/register", status_code=202)
    def register(body: RegisterIn, session: Session = Depends(db)):
        email = body.email.lower()
        # Same answer whether or not the address exists, so this cannot be used to probe accounts.
        if session.scalar(select(User).where(User.email == email)) is None:
            session.add(User(email=email, full_name=body.full_name.strip(),
                             password_hash=security.hash_password(body.password)))
            audit(session, email, "register", email)
            session.commit()
        return {"status": "pending_approval",
                "message": "If this address can be registered, an administrator will review the request."}

    @app.post("/auth/login")
    def login(body: LoginIn, session: Session = Depends(db)):
        email = body.email.lower()
        user = session.scalar(select(User).where(User.email == email))
        now = utcnow()
        if user is None:
            security.burn_verify(body.password)
            raise _refuse(401, "invalid_credentials", "Incorrect e-mail or password.")
        if user.locked_until and _aware(user.locked_until) > now:
            raise _refuse(429, "locked", "Too many failed attempts. Try again later.")
        if not security.verify_password(body.password, user.password_hash):
            user.failed_logins += 1
            if user.failed_logins >= settings.max_failed_logins:
                user.locked_until = now + timedelta(minutes=settings.lock_minutes)
                user.failed_logins = 0
                audit(session, email, "lockout", email)
            session.commit()
            raise _refuse(401, "invalid_credentials", "Incorrect e-mail or password.")
        user.failed_logins = 0
        user.locked_until = None

        refusals = {"pending": ("pending_approval", "Your registration is waiting for administrator approval."),
                    "rejected": ("rejected", "This registration was declined."),
                    "paused": ("account_paused", PAUSED_MESSAGE),
                    "removed": ("removed", "This account was removed by an administrator."),
                    "suspended": ("removed", "This account was removed by an administrator.")}
        if user.status in refusals:
            session.commit()
            raise _refuse(403, *refusals[user.status])

        if body.client == "admin":
            if user.role != "admin":
                session.commit()
                raise _refuse(403, "not_admin", "Administrator access required.")
            device = None
        else:
            if user.role == "admin":
                session.commit()
                raise _refuse(403, "use_admin_app", "Administrator accounts sign in with the admin application.")
            device = body.device_id.strip()
            if not device:
                raise _refuse(422, "device_required", "A device identifier is required.")
            if user.approved_device_id is None and settings.auto_bind_first_device:
                user.approved_device_id, user.approved_device_name = device, body.device_name or device
                audit(session, email, "device_bound", email, user.approved_device_name)
            elif user.approved_device_id != device:
                req = session.scalar(select(DeviceRequest).where(
                    DeviceRequest.user_id == user.id, DeviceRequest.device_id == device))
                if req is None:
                    session.add(DeviceRequest(user_id=user.id, device_id=device,
                                              device_name=body.device_name or device))
                    audit(session, email, "device_requested", email, body.device_name)
                elif req.status != "pending":
                    req.status, req.requested_at, req.decided_at, req.decided_by = "pending", now, None, None
                    audit(session, email, "device_requested", email, body.device_name)
                session.commit()
                raise _refuse(403, "device_not_approved",
                              "This computer is not approved. An administrator has been asked to approve it; "
                              "the currently approved computer is not affected.")
        audit(session, email, "login", email, body.client)
        user.last_login_at = now
        session.commit()
        token = security.make_token(settings.jwt_secret, user_id=user.id, role=user.role, device_id=device,
                                    token_version=user.token_version, audience=body.client,
                                    ttl_minutes=settings.token_ttl_minutes)
        return {"access_token": token, "token_type": "bearer", "expires_in": settings.token_ttl_minutes * 60,
                "role": user.role, "full_name": user.full_name}

    @app.get("/auth/me")
    def me(user: User = Depends(current_user)):
        return {"email": user.email, "full_name": user.full_name, "role": user.role,
                "device": user.approved_device_name}

    @app.post("/stats/snapshot")
    def upload_snapshot(body: SnapshotIn, user: User = Depends(current_user_even_paused),
                        session: Session = Depends(db)):
        """Automation.exe sends its locally saved dashboard once per sign-in (and after a run that ends in an
        administrator pause). The newest snapshot replaces the previous one."""
        row = session.get(UserSnapshot, user.id) or UserSnapshot(user_id=user.id)
        row.synced_at = utcnow()
        row.last_run_recipients = body.totals.last_run_recipients
        row.payload = body.model_dump_json()
        session.add(row)
        session.commit()
        return {"status": "stored"}

    @app.get("/auth/status")
    def account_status(user: User = Depends(current_user_even_paused)):
        """Checked before a run starts and after it ends; a paused account is told so (200, not an error)."""
        return {"status": user.status}

    @app.post("/auth/confirm-password")
    def confirm_password(body: ConfirmIn, user: User = Depends(current_user), session: Session = Depends(db)):
        """Re-authentication before a local sender password is shown. Only this account password travels."""
        now = utcnow()
        if user.locked_until and _aware(user.locked_until) > now:
            raise _refuse(429, "locked", "Too many failed attempts. Try again later.")
        if not security.verify_password(body.password, user.password_hash):
            user.failed_logins += 1
            if user.failed_logins >= settings.max_failed_logins:
                user.locked_until = now + timedelta(minutes=settings.lock_minutes)
                user.failed_logins = 0
                audit(session, user.email, "lockout", user.email, "confirm-password")
            session.commit()
            raise _refuse(401, "invalid_credentials", "Incorrect password.")
        user.failed_logins = 0
        audit(session, user.email, "password_confirmed", user.email)
        session.commit()
        return {"status": "confirmed"}

    # ------------------------------------------------------------------ admin API
    def _block_reasons(session, users):
        """Why each blocked account is blocked: the newest remove/reject audit entry, with the admin's own words."""
        emails = [u.email for u in users if u.status in REMOVED]
        if not emails:
            return {}
        reasons = {}
        for a in session.scalars(select(AuditLog).where(AuditLog.action.in_(BLOCK_ACTIONS), AuditLog.target.in_(emails))
                                 .order_by(AuditLog.id)):
            what = "Registration rejected" if a.action == "reject" else "Access removed"
            reasons[a.target] = f"{what} by {a.actor} on {_aware(a.at).date().isoformat()}" + (f": {a.detail}" if a.detail else "")
        return reasons

    def _user_row(u, snap=None, reasons=None):
        blocked = u.status in REMOVED
        return {"blocked_reason": ((reasons or {}).get(u.email) or ("Registration rejected" if u.status == "rejected"
                                                                     else "Access removed")) if blocked else "",
                "id": u.id, "email": u.email, "full_name": u.full_name, "role": u.role,
                "status": "removed" if u.status == "suspended" else u.status,
                "device": u.approved_device_name, "created_at": u.created_at.isoformat(),
                "last_login_at": _aware(u.last_login_at).isoformat() if u.last_login_at else "",
                "last_run_recipients": snap.last_run_recipients if snap else None,
                "snapshot_at": _aware(snap.synced_at).isoformat() if snap else ""}

    @app.get("/admin/users")
    def list_users(status: str | None = Query(None), admin: User = Depends(current_admin),
                   session: Session = Depends(db)):
        q = (select(User, UserSnapshot).outerjoin(UserSnapshot, UserSnapshot.user_id == User.id)
             .where(User.role == "user").order_by(User.created_at))
        if status:
            q = q.where(User.status.in_(REMOVED) if status == "removed" else User.status == status)
        rows = list(session.execute(q))
        reasons = _block_reasons(session, [u for u, _ in rows])
        return [_user_row(u, snap, reasons) for u, snap in rows]

    @app.get("/admin/summary")
    def summary(tz_offset_minutes: int = Query(0, ge=-14 * 60, le=14 * 60), admin: User = Depends(current_admin),
                session: Session = Depends(db)):
        """Dashboard counts. Active Today = signed in successfully since the admin's local midnight."""
        offset = timedelta(minutes=tz_offset_minutes)
        local_now = utcnow() + offset
        midnight = local_now.replace(hour=0, minute=0, second=0, microsecond=0) - offset
        users = list(session.scalars(select(User).where(User.role == "user")))
        count = lambda states: sum(u.status in states for u in users)  # noqa: E731
        return {"approved": count(("approved",)), "pending": count(("pending",)), "paused": count(("paused",)),
                "removed": count(REMOVED), "blocked": count(REMOVED),
                "active_today": sum(bool(u.last_login_at) and _aware(u.last_login_at) >= midnight for u in users)}

    @app.get("/admin/users/{user_id}/snapshot")
    def user_snapshot(user_id: int, admin: User = Depends(current_admin), session: Session = Depends(db)):
        user = session.get(User, user_id)
        if user is None or user.role != "user":
            raise _refuse(404, "not_found", "No such user.")
        snap = session.get(UserSnapshot, user_id)
        return {"user": _user_row(user, snap, _block_reasons(session, [user])),
                "snapshot": json.loads(snap.payload) if snap else None}

    def _set_status(user_id, new_status, allowed_from, action, admin, session, reason=""):
        user = session.get(User, user_id)
        if user is None or user.role != "user":
            raise _refuse(404, "not_found", "No such user.")
        if user.status not in allowed_from:
            raise _refuse(409, "bad_state", f"Cannot {action} a user who is {user.status}.")
        previous, user.status = user.status, new_status
        if new_status == "approved" and previous != "paused":
            user.approved_at, user.approved_by = utcnow(), admin.email
        elif new_status in REMOVED:
            user.token_version += 1  # emergency revocation: signs the user out everywhere at once
        audit(session, admin.email, action, user.email, reason.strip())
        session.commit()
        return _user_row(user, reasons=_block_reasons(session, [user]))

    # pause / resume are the normal, graceful path: the session stays valid so a running automation can finish.
    # remove is the emergency revocation: every session ends at once (token_version bump in _set_status).
    for path, new, frm, act in (("approve", "approved", ("pending",), "approve"),
                                ("reject", "rejected", ("pending",), "reject"),
                                ("pause", "paused", ("approved",), "pause"),
                                ("resume", "approved", ("paused",), "resume"),
                                ("remove", "removed", ("approved", "paused", "pending", "suspended"), "remove"),
                                ("reinstate", "approved", ("removed", "suspended", "rejected"), "reinstate")):
        def handler(user_id: int, body: ReasonIn | None = None, admin: User = Depends(current_admin),
                    session: Session = Depends(db), _n=new, _f=frm, _a=act):
            return _set_status(user_id, _n, _f, _a, admin, session, body.reason if body else "")
        app.post(f"/admin/users/{{user_id}}/{path}", name=f"user_{path}")(handler)

    # Bulk pause / resume: the same graceful pause as one user (sessions stay valid, a running automation
    # finishes, then the user is signed out). Pause All touches approved users only, Resume All paused users only.
    def _bulk(frm, new, action, admin, session):
        users = list(session.scalars(select(User).where(User.role == "user", User.status == frm).order_by(User.id)))
        for u in users:
            u.status = new
            audit(session, admin.email, action, u.email, "bulk")
        audit(session, admin.email, action + "_all", f"{len(users)} user(s)", ", ".join(u.email for u in users)[:4000])
        session.commit()
        return {"changed": len(users)}

    @app.post("/admin/users/pause-all")
    def pause_all(admin: User = Depends(current_admin), session: Session = Depends(db)):
        return _bulk("approved", "paused", "pause", admin, session)

    @app.post("/admin/users/resume-all")
    def resume_all(admin: User = Depends(current_admin), session: Session = Depends(db)):
        return _bulk("paused", "approved", "resume", admin, session)

    @app.post("/admin/users/{user_id}/revoke-device")
    def revoke_device(user_id: int, admin: User = Depends(current_admin), session: Session = Depends(db)):
        user = session.get(User, user_id)
        if user is None or user.role != "user":
            raise _refuse(404, "not_found", "No such user.")
        user.approved_device_id = user.approved_device_name = None
        user.token_version += 1
        audit(session, admin.email, "device_revoked", user.email)
        session.commit()
        return _user_row(user)

    @app.get("/admin/device-requests")
    def list_device_requests(status: str = Query("pending"), admin: User = Depends(current_admin),
                             session: Session = Depends(db)):
        rows = session.execute(select(DeviceRequest, User).join(User, User.id == DeviceRequest.user_id)
                               .where(DeviceRequest.status == status).order_by(DeviceRequest.requested_at))
        return [{"id": r.id, "user_id": u.id, "email": u.email, "device_name": r.device_name,
                 "current_device": u.approved_device_name, "requested_at": r.requested_at.isoformat()}
                for r, u in rows]

    def _decide(request_id, approve, admin, session):
        req = session.get(DeviceRequest, request_id)
        if req is None:
            raise _refuse(404, "not_found", "No such request.")
        if req.status != "pending":
            raise _refuse(409, "bad_state", f"Request already {req.status}.")
        user = session.get(User, req.user_id)
        req.status = "approved" if approve else "denied"
        req.decided_at, req.decided_by = utcnow(), admin.email
        if approve:
            # Transfer: the new computer becomes the only approved one; the old one is signed out.
            user.approved_device_id, user.approved_device_name = req.device_id, req.device_name
            user.token_version += 1
            for other in session.scalars(select(DeviceRequest).where(
                    DeviceRequest.user_id == user.id, DeviceRequest.status == "pending",
                    DeviceRequest.id != req.id)):
                other.status, other.decided_at, other.decided_by = "denied", utcnow(), admin.email
        audit(session, admin.email, "device_transfer_approved" if approve else "device_transfer_denied",
              user.email, req.device_name)
        session.commit()
        return {"id": req.id, "status": req.status}

    @app.post("/admin/device-requests/{request_id}/approve")
    def approve_transfer(request_id: int, admin: User = Depends(current_admin), session: Session = Depends(db)):
        return _decide(request_id, True, admin, session)

    @app.post("/admin/device-requests/{request_id}/deny")
    def deny_transfer(request_id: int, admin: User = Depends(current_admin), session: Session = Depends(db)):
        return _decide(request_id, False, admin, session)

    @app.get("/admin/audit")
    def audit_log(limit: int = Query(100, ge=1, le=500), admin: User = Depends(current_admin),
                  session: Session = Depends(db)):
        rows = session.scalars(select(AuditLog).order_by(AuditLog.id.desc()).limit(limit))
        return [{"at": a.at.isoformat(), "actor": a.actor, "action": a.action, "target": a.target,
                 "detail": a.detail} for a in rows]

    return app
