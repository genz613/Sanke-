"""Verified SQLite backups and fail-closed migration checks."""

import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4


def integrity_check(conn):
    results = [row[0] for row in conn.execute("PRAGMA integrity_check")]
    if results != ["ok"]:
        raise RuntimeError(f"Database integrity check failed: {results}")
    if conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise RuntimeError("Database foreign-key validation failed")


def backup_database(conn, path, version):
    path = Path(path)
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d_%H%M%S_%f")
    backup = path.with_name(f"{path.stem}.pre_schema_v{version}_{stamp}_{uuid4().hex[:8]}.db")
    # Reserve a unique name without ever overwriting an earlier backup.
    with backup.open("xb"):
        pass
    target = sqlite3.connect(str(backup))
    try:
        conn.backup(target)  # Includes committed WAL pages; copying the .db alone does not.
        integrity_check(target)
    finally:
        target.close()
    with backup.open("r+b") as handle:
        os.fsync(handle.fileno())
    return backup


def guarded_migration(conn, path, version, migrate):
    marker = Path(str(path) + ".migration_pending.json")
    if marker.exists():
        raise RuntimeError(f"Unfinished migration requires operator review: {marker}")
    integrity_check(conn)
    old_version = conn.execute("PRAGMA user_version").fetchone()[0]
    if old_version > version:
        raise ValueError(f"Database schema {old_version} is newer than supported schema {version}")
    if old_version == version:
        return
    has_data = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchone()
    backup = backup_database(conn, path, version) if has_data else None
    with marker.open("x", encoding="utf-8") as handle:
        json.dump({"from_version": old_version, "to_version": version,
                   "backup": str(backup) if backup else None}, handle)
        handle.flush()
        os.fsync(handle.fileno())
    try:
        migrate()
        integrity_check(conn)
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        # If COMMIT already succeeded, keep the marker: the next startup must
        # not skip a failed post-commit check just because user_version advanced.
        if conn.execute("PRAGMA user_version").fetchone()[0] == old_version:
            marker.unlink()
        raise
    marker.unlink()
