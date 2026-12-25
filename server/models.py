"""Auth service data model. Portable types: runs on PostgreSQL in production, SQLite in tests."""

from datetime import datetime, timezone

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow():
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str] = mapped_column(String(320), unique=True, index=True)
    full_name: Mapped[str] = mapped_column(String(200))
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(16), default="user")            # user | admin
    # pending | approved | paused | removed | rejected (| suspended: older name for removed)
    status: Mapped[str] = mapped_column(String(16), default="pending")
    approved_device_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    approved_device_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    token_version: Mapped[int] = mapped_column(Integer, default=0)
    failed_logins: Mapped[int] = mapped_column(Integer, default=0)          # unused since Throttle; kept for old rows
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    approved_by: Mapped[str | None] = mapped_column(String(320), nullable=True)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    must_change_password: Mapped[bool | None] = mapped_column(Boolean, default=False, nullable=True)
    # A requested new password (hash only). It replaces password_hash when an administrator approves it.
    pending_password_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)
    password_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Throttle(Base):
    """Attempt counter for one fixed window. The key is a hash, so no address or e-mail is stored."""
    __tablename__ = "auth_throttle"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    count: Mapped[int] = mapped_column(Integer)
    resets_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class DeviceRequest(Base):
    """A second computer asking for access. The approved device keeps working meanwhile."""
    __tablename__ = "device_requests"
    __table_args__ = (UniqueConstraint("user_id", "device_id", name="uq_device_request"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    device_id: Mapped[str] = mapped_column(String(128))
    device_name: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(16), default="pending")       # pending | approved | denied
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decided_by: Mapped[str | None] = mapped_column(String(320), nullable=True)


class AuditLog(Base):
    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    actor: Mapped[str] = mapped_column(String(320))
    action: Mapped[str] = mapped_column(String(64))
    target: Mapped[str] = mapped_column(String(320), default="")
    detail: Mapped[str] = mapped_column(Text, default="")


class UserSnapshot(Base):
    """The dashboard snapshot Automation.exe uploads at a successful sign-in (and after a run that ends
    in an administrator pause). One row per user, replaced each time. JSON validated by the API: counts,
    sender e-mail IDs and states only; never passwords, recipient addresses or message content."""
    __tablename__ = "user_snapshots"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_run_recipients: Mapped[int] = mapped_column(Integer, default=0)
    payload: Mapped[str] = mapped_column(Text)


# Added in place to databases made before them.
ADDED_COLUMNS = {"users": {"last_login_at": "TIMESTAMP", "must_change_password": "BOOLEAN",
                           "pending_password_hash": "VARCHAR(255)",
                           "password_requested_at": "TIMESTAMP WITH TIME ZONE"}}


def prepare_schema(engine):
    """Create missing tables, and add the few nullable columns create_all() never adds to an existing table."""
    from sqlalchemy import inspect, text
    with engine.begin() as conn:
        if engine.dialect.name == "postgresql":      # several serverless instances may start at once: one at a time
            conn.execute(text("SELECT pg_advisory_xact_lock(20261223)"))
        Base.metadata.create_all(conn)
        insp = inspect(conn)
        for table, cols in ADDED_COLUMNS.items():
            have = {c["name"] for c in insp.get_columns(table)}
            for name, sql_type in cols.items():
                if name not in have:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {sql_type}"))
