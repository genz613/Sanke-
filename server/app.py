"""Central authentication and device authorization (FastAPI).

Flow: register -> admin approves -> first login from a computer binds that computer
(configurable) -> any other computer is blocked and queued for admin transfer approval
while the approved computer keeps working. Automation.exe and Admin.exe use separate
token audiences. Application login only; unrelated to Outlook sender accounts.
"""

import hashlib
import ipaddress
import json
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Annotated

import jwt
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, EmailStr, Field, StringConstraints
from sqlalchemy import case, create_engine, delete, select, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from server import security
from server.models import AuditLog, DeviceRequest, Throttle, User, UserSnapshot, prepare_schema, utcnow


@dataclass
class Settings:
    database_url: str
    jwt_secret: str
    token_ttl_minutes: int = 720
    auto_bind_first_device: bool = False
    max_failed_logins: int = 5            # per account and network address
    lock_minutes: int = 15
    max_failed_per_ip: int = 30           # per network address, over all accounts
    max_registrations_per_hour: int = 10  # per network address
    behind_vercel: bool = False           # trust the client address Vercel sets (it overwrites any sent by a client)


def settings_from_env():
    secret = os.environ.get("AUTH_JWT_SECRET", "")
    if len(secret) < 32:
        raise RuntimeError("AUTH_JWT_SECRET must be set to a random value of at least 32 characters")
    return Settings(
        database_url=os.environ.get("DATABASE_URL", "sqlite:///./auth_dev.db"),
        jwt_secret=secret,
        token_ttl_minutes=int(os.environ.get("AUTH_TOKEN_TTL_MINUTES", "720")),
        auto_bind_first_device=os.environ.get("AUTH_AUTO_BIND_FIRST_DEVICE", "0") == "1",
        behind_vercel=os.environ.get("VERCEL") == "1")


# ------------------------------------------------------------------ request models
def _printable(value):
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError("control characters are not allowed")      # PostgreSQL also refuses NUL
    return value


def _log_text(value):
    return "".join(c for c in value if c in "\n\r\t" or (ord(c) >= 32 and ord(c) != 127))


Printable = Annotated[str, AfterValidator(_printable)]


class RegisterIn(BaseModel):
    email: EmailStr
    full_name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200),
                         AfterValidator(_printable)]
    password: str = Field(min_length=security.MIN_PASSWORD, max_length=256)
    device_id: Printable = Field(default="", max_length=128)
    device_name: Printable = Field(default="", max_length=200)


class LoginIn(BaseModel):
    email: EmailStr
    password: str = Field(max_length=256)
    client: str = Field(pattern="^(automation|admin)$")
    device_id: Printable = Field(default="", max_length=128)
    device_name: Printable = Field(default="", max_length=200)


class ChangePasswordIn(BaseModel):
    email: EmailStr
    password: str = Field(max_length=256)
    new_password: str = Field(min_length=security.MIN_PASSWORD, max_length=256)


class PasswordDecisionIn(BaseModel):
    requested_at: str = Field(max_length=64)          # the request the admin saw; a newer one needs a new decision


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
    generated_at: AwareDatetime
    totals: SnapshotTotals
    senders: list[SenderSnapshot] = Field(default_factory=list, max_length=5000)
    last_run_log: Annotated[str, Field(max_length=65536), AfterValidator(_log_text)] = ""
    last_run_status: Short = ""
    last_run_finished_at: Annotated[str, Field(max_length=40)] = ""


class ConfirmIn(BaseModel):
    password: str = Field(max_length=256)


class ReasonIn(BaseModel):
    reason: Annotated[str, AfterValidator(lambda v: v.replace("\0", ""))] = Field(default="", max_length=300)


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
    elif not settings.database_url.startswith("sqlite"):
        kw = {"pool_pre_ping": True, "pool_recycle": 300}      # hosted PostgreSQL closes idle connections
    engine = create_engine(settings.database_url, **kw)
    prepare_schema(engine)
    Session_ = sessionmaker(engine, expire_on_commit=False)
    bearer = HTTPBearer(auto_error=False)
    app = FastAPI(title="Outlook Automation auth service", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.session_factory = Session_
    app.state.engine = engine
    app.state.settings = settings

    def db():
        with Session_() as session:
            yield session

    def audit(session, actor, action, target="", detail=""):
        session.add(AuditLog(actor=actor, action=action, target=target, detail=detail))

    # ------------------------------------------------------------------ throttling
    def client_ip(request):
        ip = request.headers.get("x-vercel-forwarded-for", "").split(",")[0].strip() if settings.behind_vercel else ""
        ip = ip or (request.client.host if request.client else "unknown")
        try:
            if ipaddress.ip_address(ip).version == 6:          # one subscriber usually holds a whole /64
                return str(ipaddress.ip_network(ip + "/64", strict=False))
        except ValueError:
            pass
        return ip

    def hit(session, minutes, *parts):
        """Count one attempt in a fixed window. Atomic in the database, so parallel requests cannot slip through.
        Returns (key, attempts so far)."""
        key, now = hashlib.sha256("|".join(parts).encode()).hexdigest(), utcnow()
        insert = (postgresql if engine.dialect.name == "postgresql" else sqlite).insert(Throttle)
        insert = insert.values(key=key, count=1, resets_at=now + timedelta(minutes=minutes))
        expired = Throttle.resets_at <= now
        count = session.execute(insert.on_conflict_do_update(index_elements=[Throttle.key], set_={
            "count": case((expired, 1), else_=Throttle.count + 1),
            "resets_at": case((expired, insert.excluded.resets_at), else_=Throttle.resets_at),
        }).returning(Throttle.count)).scalar_one()
        if count == 1:
            session.execute(delete(Throttle).where(Throttle.resets_at <= now))
        session.commit()
        return key, count

    def check_password(session, request, email, password):
        """The user for a correct password, else 401/429. Every attempt is counted before the password is checked.

        Limits are per account AND network address, so a stranger cannot lock the owner out, and they apply to
        unknown addresses too, so they do not reveal which accounts exist.
        ponytail: no account-wide limit; a botnet gets 5 guesses per address. Add a CAPTCHA/MFA if that matters.
        """
        ip = client_ip(request)
        pair, tries = hit(session, settings.lock_minutes, "login", email, ip)
        if tries > settings.max_failed_logins:
            raise _refuse(429, "locked", "Too many failed attempts. Try again later.")
        address, from_ip = hit(session, settings.lock_minutes, "login-ip", ip)
        if from_ip > settings.max_failed_per_ip:
            raise _refuse(429, "locked", "Too many failed attempts. Try again later.")
        user = session.scalar(select(User).where(User.email == email))
        if user is None:
            security.burn_verify(password)
        if user is None or not security.verify_password(password, user.password_hash):
            if user is not None and tries == settings.max_failed_logins:
                audit(session, email, "lockout", email, ip)
                session.commit()
            raise _refuse(401, "invalid_credentials", "Incorrect e-mail or password.")
        session.execute(delete(Throttle).where(Throttle.key == pair))
        session.execute(update(Throttle).where(Throttle.key == address, Throttle.count > 0)
                        .values(count=Throttle.count - 1))
        session.commit()
        return user

    def refuse_inactive(user):
        refusals = {"pending": ("pending_approval", "Your registration is waiting for administrator approval."),
                    "rejected": ("rejected", "This registration was declined."),
                    "paused": ("account_paused", PAUSED_MESSAGE),
                    "removed": ("removed", "This account was removed by an administrator."),
                    "suspended": ("removed", "This account was removed by an administrator.")}
        if user.status in refusals:
            raise _refuse(403, *refusals[user.status])

    def new_token(user, audience, device):
        return {"access_token": security.make_token(
                    settings.jwt_secret, user_id=user.id, role=user.role, device_id=device,
                    token_version=user.token_version, audience=audience, ttl_minutes=settings.token_ttl_minutes),
                "token_type": "bearer", "expires_in": settings.token_ttl_minutes * 60}

    def authenticate(audience, allow_paused=False):
        def dep(cred: HTTPAuthorizationCredentials | None = Depends(bearer), session: Session = Depends(db)):
            if cred is None:
                raise _refuse(401, "missing_token", "Sign in required.")
            try:
                claims = security.read_token(settings.jwt_secret, cred.credentials, audience)
            except jwt.ExpiredSignatureError:
                raise _refuse(401, "token_expired", "Your session has expired. Sign in again.")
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
    def register(body: RegisterIn, request: Request, session: Session = Depends(db)):
        email = body.email.lower()
        if hit(session, 60, "register", client_ip(request))[1] > settings.max_registrations_per_hour:
            raise _refuse(429, "rate_limited", "Too many registration requests. Try again later.")
        # Same answer and the same work whether or not the address exists, so this cannot be used to probe accounts.
        password_hash = security.hash_password(body.password)
        dev_id = body.device_id.strip() or None
        dev_name = (body.device_name.strip() or dev_id) if dev_id else None
        if session.scalar(select(User).where(User.email == email)) is None:
            session.add(User(email=email, full_name=body.full_name, password_hash=password_hash,
                             approved_device_id=dev_id, approved_device_name=dev_name))
            audit(session, email, "register", email, dev_name or "")
            try:
                session.commit()
            except IntegrityError:                       # the same address registered in parallel
                session.rollback()
        return {"status": "pending_approval",
                "message": "If this address can be registered, an administrator will review the request."}

    @app.post("/auth/login")
    def login(body: LoginIn, request: Request, session: Session = Depends(db)):
        email, now = body.email.lower(), utcnow()
        user = check_password(session, request, email, body.password)
        refuse_inactive(user)
        if user.must_change_password:
            raise _refuse(403, "password_change_required",
                          "Your password was reset. Press Change password and choose a new one.")

        if body.client == "admin":
            if user.role != "admin":
                raise _refuse(403, "not_admin", "Administrator access required.")
            device = None
        else:
            if user.role == "admin":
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
                              "This computer is not approved for this account. An administrator has been asked to "
                              "approve this device before Automation can open.")
        audit(session, email, "login", email, body.client)
        user.last_login_at = now
        session.commit()
        return {**new_token(user, body.client, device), "role": user.role, "full_name": user.full_name}

    @app.post("/auth/refresh")
    def refresh(user: User = Depends(current_user_even_paused)):
        """A new token for a session that is still allowed, so a long run is not cut off when the first one expires."""
        return new_token(user, "automation", user.approved_device_id)

    @app.post("/auth/change-password")
    def change_password(body: ChangePasswordIn, request: Request, session: Session = Depends(db)):
        """Needs the current (or temporary) password. A user's new password only takes effect once an administrator
        approves it. It is direct for administrators, and after an administrator reset, which is itself the approval."""
        user = check_password(session, request, body.email.lower(), body.password)
        checked = user.password_hash
        session.refresh(user, with_for_update=True)
        if user.password_hash != checked:                    # reset or approved while this request was running
            raise _refuse(401, "invalid_credentials", "Incorrect e-mail or password.")
        refuse_inactive(user)
        if body.new_password == body.password:
            raise _refuse(422, "same_password", "Choose a password that differs from the current one.")
        new_hash = security.hash_password(body.new_password)
        if user.role != "admin" and not user.must_change_password:
            user.pending_password_hash, user.password_requested_at = new_hash, utcnow()
            audit(session, user.email, "password_change_requested", user.email)
            session.commit()
            return {"status": "pending_approval", "message": "Request sent. The password changes when an administrator "
                    "approves it. Until then, sign in with your current password."}
        user.password_hash = new_hash
        user.must_change_password = False
        user.token_version += 1
        audit(session, user.email, "password_changed", user.email)
        session.commit()
        return {"status": "changed", "message": "Password changed. Sign in with the new password."}

    @app.get("/auth/me")
    def me(user: User = Depends(current_user)):
        return {"email": user.email, "full_name": user.full_name, "role": user.role,
                "device": user.approved_device_name}

    @app.post("/stats/snapshot")
    def upload_snapshot(body: SnapshotIn, user: User = Depends(current_user_even_paused),
                        session: Session = Depends(db)):
        """Automation.exe sends its locally saved dashboard once per sign-in (and after a run that ends in an
        administrator pause). The newest snapshot replaces the previous one; a late, older one is ignored."""
        row = session.get(UserSnapshot, user.id, with_for_update=True)
        # A computer whose clock runs ahead must not block its own later snapshots.
        body.generated_at = min(body.generated_at, utcnow())
        if row is None:
            row = UserSnapshot(user_id=user.id)
        elif body.generated_at < _aware(datetime.fromisoformat(json.loads(row.payload)["generated_at"])):
            return {"status": "ignored_older"}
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
        key, tries = hit(session, settings.lock_minutes, "confirm", str(user.id))
        if tries > settings.max_failed_logins:
            raise _refuse(429, "locked", "Too many failed attempts. Try again later.")
        if not security.verify_password(body.password, user.password_hash):
            if tries == settings.max_failed_logins:
                audit(session, user.email, "lockout", user.email, "confirm-password")
                session.commit()
            raise _refuse(401, "invalid_credentials", "Incorrect password.")
        session.execute(delete(Throttle).where(Throttle.key == key))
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
            user.pending_password_hash = user.password_requested_at = None
        audit(session, admin.email, action, user.email, reason.strip())
        session.commit()
        return _user_row(user, reasons=_block_reasons(session, [user]))

    def _status_handler(new_status, allowed_from, action):
        # A closure on purpose: extra handler parameters would become query inputs a caller could set.
        def handler(user_id: int, body: ReasonIn | None = None, admin: User = Depends(current_admin),
                    session: Session = Depends(db)):
            return _set_status(user_id, new_status, allowed_from, action, admin, session, body.reason if body else "")
        return handler

    # pause / resume are the normal, graceful path: the session stays valid so a running automation can finish.
    for path, new, frm, act in (("approve", "approved", ("pending",), "approve"),
                                ("reject", "rejected", ("pending",), "reject"),
                                ("pause", "paused", ("approved",), "pause"),
                                ("resume", "approved", ("paused",), "resume"),
                                ("reinstate", "approved", ("removed", "suspended", "rejected"), "reinstate")):
        app.post(f"/admin/users/{{user_id}}/{path}", name=f"user_{path}")(_status_handler(new, frm, act))

    @app.post("/admin/users/{user_id}/remove", name="user_remove")
    def remove_user(user_id: int, body: ReasonIn | None = None, admin: User = Depends(current_admin),
                    session: Session = Depends(db)):
        """Permanent user removal: deletes account, device binding, and snapshot; sessions end immediately
        and the user must submit a new account request to use the app again."""
        user = session.get(User, user_id)
        if user is None or user.role != "user":
            raise _refuse(404, "not_found", "No such user.")
        email = user.email
        reason = body.reason.strip() if body else ""
        audit(session, admin.email, "remove", email, reason)
        session.execute(delete(DeviceRequest).where(DeviceRequest.user_id == user.id))
        session.execute(delete(UserSnapshot).where(UserSnapshot.user_id == user.id))
        session.delete(user)
        session.commit()
        return {"id": user_id, "email": email, "status": "removed", "deleted": True}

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

    @app.post("/admin/users/{user_id}/reset-password")
    def reset_password(user_id: int, admin: User = Depends(current_admin), session: Session = Depends(db)):
        """A temporary password, shown to the admin once. The user must replace it before signing in."""
        user = session.get(User, user_id)
        if user is None or user.role != "user":
            raise _refuse(404, "not_found", "No such user.")
        temporary = security.temporary_password()
        user.password_hash = security.hash_password(temporary)
        user.pending_password_hash = user.password_requested_at = None
        user.must_change_password = True
        user.token_version += 1
        audit(session, admin.email, "password_reset", user.email)
        session.commit()
        return {"email": user.email, "temporary_password": temporary}

    @app.get("/admin/password-requests")
    def list_password_requests(admin: User = Depends(current_admin), session: Session = Depends(db)):
        rows = session.scalars(select(User).where(User.role == "user", User.pending_password_hash.is_not(None))
                               .order_by(User.password_requested_at))
        return [{"id": u.id, "email": u.email, "name": u.full_name,
                 "requested_at": _aware(u.password_requested_at).isoformat()} for u in rows]

    def _decide_password(user_id, requested_at, approve, admin, session):
        user = session.get(User, user_id, with_for_update=True)
        if (user is None or user.role != "user" or user.pending_password_hash is None
                or _aware(user.password_requested_at).isoformat() != requested_at):
            raise _refuse(409, "bad_state", "This password request is no longer waiting. Press Refresh.")
        if approve:
            user.password_hash = user.pending_password_hash
            user.token_version += 1
        user.pending_password_hash = user.password_requested_at = None
        audit(session, admin.email, "password_change_approved" if approve else "password_change_rejected", user.email)
        session.commit()
        return {"email": user.email}

    @app.post("/admin/users/{user_id}/approve-password")
    def approve_password(user_id: int, body: PasswordDecisionIn, admin: User = Depends(current_admin),
                         session: Session = Depends(db)):
        return _decide_password(user_id, body.requested_at, True, admin, session)

    @app.post("/admin/users/{user_id}/reject-password")
    def reject_password(user_id: int, body: PasswordDecisionIn, admin: User = Depends(current_admin),
                        session: Session = Depends(db)):
        return _decide_password(user_id, body.requested_at, False, admin, session)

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
