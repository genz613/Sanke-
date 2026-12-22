import sqlite3
from pathlib import Path

import pytest

from mail_engine.stats import migration_safety, schema
from mail_engine.stats.database_lock import DatabaseLock
from mail_engine.stats.sqlite_manager import SchemaManager


def legacy(path):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE preserved(payload TEXT)")
    conn.execute("INSERT INTO preserved VALUES ('retained')")
    conn.commit()
    return conn


def test_migration_backup_includes_wal_and_is_not_recreated_on_startup(tmp_path):
    path = tmp_path / "automation.db"
    conn = legacy(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("INSERT INTO preserved VALUES ('committed in WAL')")
    conn.commit()
    try:
        SchemaManager.init_db(str(path))
        backups = list(tmp_path.glob("automation.pre_schema_v*.db"))
        assert len(backups) == 1
        with sqlite3.connect(backups[0]) as backup:
            assert backup.execute("PRAGMA user_version").fetchone() == (0,)
            assert backup.execute("SELECT payload FROM preserved").fetchall() == [
                ("retained",), ("committed in WAL",)]
        SchemaManager.init_db(str(path))
        assert list(tmp_path.glob("automation.pre_schema_v*.db")) == backups
    finally:
        conn.close()


def test_corrupt_database_stops_before_migration(tmp_path):
    path = tmp_path / "automation.db"
    path.write_bytes(b"not a SQLite database")
    with pytest.raises(sqlite3.DatabaseError):
        SchemaManager.init_db(str(path))
    assert path.read_bytes() == b"not a SQLite database"
    assert not list(tmp_path.glob("*.pre_schema_*.db"))


def test_failed_backup_prevents_schema_change(tmp_path, monkeypatch):
    path = tmp_path / "automation.db"
    legacy(path).close()
    def fail(*args):
        raise OSError("backup volume unavailable")
    monkeypatch.setattr(migration_safety, "backup_database", fail)
    with pytest.raises(OSError, match="backup volume"):
        SchemaManager.init_db(str(path))
    with sqlite3.connect(path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (0,)
        assert conn.execute("SELECT * FROM preserved").fetchall() == [("retained",)]


def test_precommit_invariant_failure_rolls_back_and_keeps_backup(tmp_path, monkeypatch):
    path = tmp_path / "automation.db"
    legacy(path).close()
    def fail(conn):
        raise RuntimeError("invalid migrated schema")
    monkeypatch.setattr(schema, "validate_v1", fail)
    with pytest.raises(RuntimeError, match="invalid migrated schema"):
        SchemaManager.init_db(str(path))
    with sqlite3.connect(path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (0,)
        assert conn.execute("SELECT name FROM sqlite_master WHERE name='senders'").fetchone() is None
    assert len(list(tmp_path.glob("*.pre_schema_*.db"))) == 1
    assert not Path(str(path) + ".migration_pending.json").exists()


def test_postcommit_failure_blocks_subsequent_startup(tmp_path, monkeypatch):
    path = tmp_path / "automation.db"
    legacy(path).close()
    check = migration_safety.integrity_check
    def fail_after_commit(conn):
        check(conn)
        if conn.execute("PRAGMA user_version").fetchone()[0] == schema.VERSION and not conn.in_transaction:
            raise RuntimeError("post-commit validation failed")
    monkeypatch.setattr(migration_safety, "integrity_check", fail_after_commit)
    with pytest.raises(RuntimeError, match="post-commit"):
        SchemaManager.init_db(str(path))
    monkeypatch.setattr(migration_safety, "integrity_check", check)
    with pytest.raises(RuntimeError, match="operator review"):
        SchemaManager.init_db(str(path))


def test_migration_declines_an_active_campaign_lock(tmp_path):
    path = tmp_path / "automation.db"
    legacy(path).close()
    with DatabaseLock(path):
        with pytest.raises(RuntimeError, match="already in use"):
            SchemaManager.init_db(str(path))
