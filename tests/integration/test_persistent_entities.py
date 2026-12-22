"""Patch 1: stable identities and restrictions; no browser or production data."""

import csv
import sqlite3
import subprocess
import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from mail_engine.config import config
from mail_engine.recipient import RecipientManager
from mail_engine.sender import SenderManager
from mail_engine.stats import DatabaseManager, SyncManager
from mail_engine.stats import schema
from mail_engine.stats.sqlite_manager import SchemaManager
from mail_engine.templates import ContentManager


def write(path, headers, rows):
    with path.open("w", newline="", encoding="utf-8") as handle:
        csv.writer(handle).writerows([headers, *rows])


@pytest.fixture
def store(tmp_path, monkeypatch):
    DatabaseManager.reset_instance()
    ContentManager.reset_instance()
    sp, rp = tmp_path / "senders.csv", tmp_path / "recipients.csv"
    for name, value in {
        "DB_PATH": str(tmp_path / "automation.db"), "ACTIVE_FOLDER": "campaign-a",
        "DATA_DIR": str(tmp_path), "SENDER_EXCEL_PATH": str(sp), "RECIPIENT_EXCEL_PATH": str(rp),
    }.items():
        monkeypatch.setattr(config, name, value)
    write(sp, ["Email", "Password", "Status"], [])
    write(rp, ["Email", "Status"], [])
    sync = SyncManager()
    yield SimpleNamespace(sync=sync, db=sync.db, sp=sp, rp=rp, path=tmp_path / "automation.db")
    DatabaseManager.reset_instance()
    ContentManager.reset_instance()


def entity(store, table, email, folder="campaign-a"):
    return store.db.fetch_one(f"SELECT * FROM {table} WHERE folder=? AND email=?", (folder, email))


def seed(store, restriction="NEED_VERIFICATION", recipient_status="SEND_UNCONFIRMED"):
    write(store.sp, ["Email", "Password", "01-01-2000"], [["sender@example.test", "pw", restriction]])
    write(store.rp, ["Email", "01-01-2000"], [["held@example.test", recipient_status]])
    store.sync.import_from_excel()


@pytest.mark.parametrize("restriction", ["BLOCKED", "NEED_VERIFICATION"])
def test_restrictions_survive_blank_status_rollover_and_restart(store, restriction):
    seed(store, restriction)
    before = entity(store, "senders", "sender@example.test")
    assert before["restriction"] == restriction and before["status"] is None
    store.db.execute("UPDATE senders SET status='L(88)', status_date='2000-01-01'")
    write(store.sp, ["Email", "Password", "01-01-2000"], [["sender@example.test", "new-password", ""]])
    DatabaseManager.reset_instance()
    store.sync = SyncManager()
    store.db = store.sync.db
    store.sync.import_from_excel()
    after = entity(store, "senders", "sender@example.test")
    assert after["id"] == before["id"]
    assert after["restriction"] == restriction
    assert after["status"] is None
    assert after["password"] == "new-password"
    assert SenderManager().get_available_rows() == []
    assert SenderManager().get_pending_rows() == []


def test_same_day_import_preserves_runtime_status_and_ids(store):
    seed(store, restriction="", recipient_status="")
    sender_id = entity(store, "senders", "sender@example.test")["id"]
    recipient_id = entity(store, "recipients", "held@example.test")["id"]
    SenderManager().mark_sender_used(sender_id, 3)
    RecipientManager().update_batch_status([recipient_id], "USED")
    store.sync.import_from_excel()  # spreadsheet is still blank
    assert entity(store, "senders", "sender@example.test")["id"] == sender_id
    assert entity(store, "senders", "sender@example.test")["status"] == str(3 * config.BCC_PER_EMAIL_MAX)
    assert entity(store, "recipients", "held@example.test")["status"] == "USED"
    assert RecipientManager().get_batch_recipients(1, sender_id) == ([], [])


@pytest.mark.parametrize("placeholder", ["None", "NaN"])
@pytest.mark.parametrize("status", ["USED", "USED-L", "PROCESSING"])
def test_protected_recipient_status_overrides_available_placeholder(store, placeholder, status):
    seed(store, restriction="", recipient_status="")
    store.db.execute("UPDATE recipients SET status=?", (placeholder,))
    write(store.rp, ["Email", "Status"], [["held@example.test", status]])

    store.sync.import_from_excel()

    assert entity(store, "recipients", "held@example.test")["status"] == status
    sender_id = entity(store, "senders", "sender@example.test")["id"]
    assert RecipientManager().get_batch_recipients(1, sender_id) == ([], [])


def test_hold_survives_removal_reintroduction_and_reactivation(store):
    seed(store)
    held_id = entity(store, "recipients", "held@example.test")["id"]
    write(store.rp, ["Email", "Status"], [])
    store.sync._import_recipients()
    removed = entity(store, "recipients", "held@example.test")
    assert (removed["active"], removed["source_present"], removed["original_row"]) == (0, 0, None)
    with pytest.raises(ValueError, match="Reintroduce"):
        RecipientManager().reactivate_recipient(held_id, "reviewed")
    write(store.rp, ["Email", "01-01-2000"], [["new@example.test", ""], ["HELD@example.test", ""]])
    store.sync._import_recipients()
    held = entity(store, "recipients", "held@example.test")
    assert (held["id"], held["original_row"], held["active"], held["status"]) == (held_id, 3, 0, "SEND_UNCONFIRMED")
    assert RecipientManager().reactivate_recipient(held_id, "explicit membership restoration")
    RecipientManager().update_batch_status([held_id], None)
    assert entity(store, "recipients", "held@example.test")["status"] == "SEND_UNCONFIRMED"
    emails, _ = RecipientManager().get_batch_recipients(5, 1)
    assert emails == ["new@example.test"]
    actions = store.db.fetch_all("SELECT action FROM entity_events WHERE entity_type='recipients'")
    assert [row["action"] for row in actions] == ["deactivated", "reactivated"]


@pytest.mark.parametrize("restriction", ["BLOCKED", "NEED_VERIFICATION", ""])
def test_sender_deletion_reintroduction_requires_explicit_reactivation(store, restriction):
    seed(store, restriction)
    sender_id = entity(store, "senders", "sender@example.test")["id"]
    write(store.sp, ["Email", "Password", "Status"], [])
    store.sync._import_senders()
    assert SenderManager().get_available_rows() == []
    with pytest.raises(ValueError, match="Reintroduce"):
        SenderManager().reactivate_sender(sender_id, "restored")
    write(store.sp, ["Email", "Password", "Status"], [["sender@example.test", "pw", ""]])
    store.sync._import_senders()
    assert SenderManager().get_available_rows() == []
    assert SenderManager().reactivate_sender(sender_id, "restored")
    assert not SenderManager().reactivate_sender(sender_id, "already restored")
    row = entity(store, "senders", "sender@example.test")
    assert row["id"] == sender_id and row["restriction"] == (restriction or None)
    assert SenderManager().get_available_rows() == ([] if restriction else [sender_id])


@pytest.mark.parametrize("restriction,operation", [
    ("BLOCKED", "unblock_sender"), ("NEED_VERIFICATION", "requeue_verified_sender"),
])
def test_explicit_clear_is_audited_and_stale_spreadsheet_cannot_undo_it(store, restriction, operation):
    seed(store, restriction)
    sender_id = entity(store, "senders", "sender@example.test")["id"]
    manager = SenderManager()
    for missing_reason in ("", "  ", None):
        with pytest.raises(ValueError, match="reason"):
            getattr(manager, operation)(sender_id, missing_reason)
    assert getattr(manager, operation)(sender_id, "manually resolved")
    assert not getattr(manager, operation)(sender_id, "already resolved")
    store.sync._import_senders()  # old restriction is still in source file
    row = entity(store, "senders", "sender@example.test")
    assert row["restriction"] is None and row["status"] == "PENDING"
    assert manager.get_pending_rows() == [sender_id]
    log = store.db.fetch_one("SELECT * FROM entity_events WHERE action='restriction_cleared'")
    assert log["previous_value"] == restriction and log["reason"] == "manually resolved"
    manager.mark_sender_need_verification(sender_id)  # a NEW actual outcome must still impose restrictions
    assert entity(store, "senders", "sender@example.test")["restriction"] == "NEED_VERIFICATION"


def test_runtime_pending_and_failed_cannot_clear_restriction(store):
    seed(store, "BLOCKED")
    sender_id = entity(store, "senders", "sender@example.test")["id"]
    manager = SenderManager()
    manager.mark_sender_pending(sender_id)
    manager.mark_sender_failed(sender_id)
    assert not manager.requeue_verified_sender(sender_id, "wrong operation")
    assert entity(store, "senders", "sender@example.test")["restriction"] == "BLOCKED"


@pytest.mark.parametrize("restriction,operation", [
    ("BLOCKED", "unblock_sender"), ("NEED_VERIFICATION", "requeue_verified_sender"),
])
def test_clearing_restriction_does_not_clear_todays_limit(store, restriction, operation):
    seed(store, "", "")
    sender_id = entity(store, "senders", "sender@example.test")["id"]
    manager = SenderManager()
    manager.mark_sender_limit_reached(sender_id, 2)
    manager._update_status(sender_id, restriction)
    assert manager.get_limit_reached_accounts() == []  # legacy effective-status reporting
    assert getattr(manager, operation)(sender_id, "resolved")
    row = entity(store, "senders", "sender@example.test")
    assert row["restriction"] is None
    assert row["status"] == f"L({2 * config.BCC_PER_EMAIL_MAX})"
    assert manager.get_pending_rows() == []
    assert manager.get_limit_reached_accounts() == ["sender@example.test"]


def test_bulk_verification_requeue_does_not_schedule_a_limited_sender(store):
    seed(store, "", "")
    sender_id = entity(store, "senders", "sender@example.test")["id"]
    manager = SenderManager()
    manager.mark_sender_limit_reached(sender_id, 2)
    manager.mark_sender_need_verification(sender_id)
    assert manager.requeue_verified_senders() == []
    assert entity(store, "senders", "sender@example.test")["restriction"] is None


def test_queue_and_inflight_recipient_updates_use_ids_after_reorder(store):
    seed(store, "", "")
    sender_id = entity(store, "senders", "sender@example.test")["id"]
    recipient_id = entity(store, "recipients", "held@example.test")["id"]
    emails, ids = RecipientManager().get_batch_recipients(1, sender_id)
    assert ids == [recipient_id] and emails == ["held@example.test"]
    write(store.sp, ["Email", "Password", "Status"], [
        ["other@example.test", "pw", ""], ["sender@example.test", "pw", ""]])
    write(store.rp, ["Email", "Status"], [["other@example.test", ""], ["held@example.test", ""]])
    store.sync.import_from_excel()
    SenderManager().mark_sender_need_verification(sender_id)
    RecipientManager().update_batch_status(ids, "SEND_UNCONFIRMED")
    assert SenderManager().get_sender_by_row(sender_id)[0] == "sender@example.test"
    assert entity(store, "senders", "sender@example.test")["original_row"] == 3
    assert entity(store, "senders", "other@example.test")["restriction"] is None
    assert entity(store, "recipients", "held@example.test")["status"] == "SEND_UNCONFIRMED"
    assert entity(store, "recipients", "other@example.test")["status"] is None


def test_export_matches_address_even_if_sheet_moves_after_import(store):
    seed(store)
    write(store.sp, ["Email", "Password", "Status"], [
        ["other@example.test", "pw", ""], ["sender@example.test", "pw", ""]])
    write(store.rp, ["Email", "Status"], [["other@example.test", ""], ["held@example.test", ""]])
    store.sync.export_to_excel()
    with store.sp.open(encoding="utf-8-sig") as handle:
        rows = list(csv.reader(handle))
    assert rows[1][2] == "" and rows[2][2] == "NEED_VERIFICATION"
    with store.rp.open(encoding="utf-8-sig") as handle:
        rows = list(csv.reader(handle))
    assert rows[1][1] == "" and rows[2][1].startswith("SEND_UNCONFIRMED|")


def test_duplicate_addresses_in_different_campaigns_are_independent(store, monkeypatch):
    seed(store)
    a_sender = entity(store, "senders", "sender@example.test")["id"]
    a_recipient = entity(store, "recipients", "held@example.test")["id"]
    monkeypatch.setattr(config, "ACTIVE_FOLDER", "campaign-b")
    seed(store, "", "")
    b_sender = entity(store, "senders", "sender@example.test", "campaign-b")["id"]
    assert b_sender != a_sender
    assert SenderManager().get_available_rows() == [b_sender]
    assert SenderManager().get_sender_by_row(a_sender)[0] is None
    for operation in (SenderManager().unblock_sender, SenderManager().reactivate_sender):
        with pytest.raises(ValueError, match="campaign"):
            operation(a_sender, "wrong campaign")
    RecipientManager().update_batch_status([a_recipient], None)
    assert entity(store, "recipients", "held@example.test")["status"] == "SEND_UNCONFIRMED"
    assert RecipientManager().get_batch_recipients(1, b_sender)[0] == ["held@example.test"]

    # Importing an empty campaign B must not deactivate campaign A's identities.
    write(store.sp, ["Email", "Password", "Status"], [])
    write(store.rp, ["Email", "Status"], [])
    store.sync.import_from_excel()
    assert entity(store, "senders", "sender@example.test")["active"] == 1
    assert entity(store, "recipients", "held@example.test")["active"] == 1


@pytest.mark.parametrize("table", ["senders", "recipients"])
def test_duplicate_addresses_within_campaign_reject_whole_import(store, table):
    seed(store)
    before = [dict(row) for row in store.db.fetch_all(f"SELECT * FROM {table}")]
    if table == "senders":
        write(store.sp, ["Email", "Password", "Status"], [
            ["sender@example.test", "pw", ""], ["SENDER@example.test", "different", ""]])
    else:
        write(store.rp, ["Email", "Status"], [["held@example.test", ""], ["HELD@example.test", ""]])
    with pytest.raises(ValueError, match="Duplicate"):
        store.sync.import_from_excel()
    assert [dict(row) for row in store.db.fetch_all(f"SELECT * FROM {table}")] == before


def test_interruption_between_lists_rolls_back_changes_and_events(store, monkeypatch):
    seed(store)
    before = {table: [dict(row) for row in store.db.fetch_all(f"SELECT * FROM {table}")]
              for table in ("senders", "recipients", "entity_events")}
    write(store.sp, ["Email", "Password", "01-01-2000"], [["new@example.test", "pw", "BLOCKED"]])
    original_file = store.sp.read_bytes()
    def interrupted():
        raise KeyboardInterrupt("simulated shutdown")
    monkeypatch.setattr(store.sync, "_import_recipients", interrupted)
    with pytest.raises(KeyboardInterrupt):
        store.sync.import_from_excel()
    assert not store.db.connection_manager.get_conn().in_transaction
    for table, rows in before.items():
        assert [dict(row) for row in store.db.fetch_all(f"SELECT * FROM {table}")] == rows
    assert store.sp.read_bytes() == original_file


def test_database_error_mid_merge_rolls_back_prior_updates(store):
    seed(store)
    store.db.execute("""CREATE TRIGGER reject_import BEFORE INSERT ON recipients
        WHEN NEW.email='reject@example.test' BEGIN SELECT RAISE(ABORT, 'interrupted import'); END""")
    write(store.rp, ["Email", "Status"], [["held@example.test", ""], ["reject@example.test", ""]])
    before = dict(entity(store, "recipients", "held@example.test"))
    with pytest.raises(sqlite3.IntegrityError, match="interrupted import"):
        store.sync._import_recipients()
    assert dict(entity(store, "recipients", "held@example.test")) == before


def test_process_exit_during_combined_import_leaves_committed_state_intact(store):
    seed(store)
    before = {table: [dict(row) for row in store.db.fetch_all(f"SELECT * FROM {table}")]
              for table in ("senders", "recipients", "entity_events")}
    write(store.sp, ["Email", "Password", "Status"], [["new@example.test", "pw", "BLOCKED"]])
    script = """
import os, sys
from mail_engine.config import config
config.DB_PATH, config.SENDER_EXCEL_PATH, config.RECIPIENT_EXCEL_PATH = sys.argv[1:]
config.ACTIVE_FOLDER = 'campaign-a'
from mail_engine.stats import SyncManager
sync = SyncManager()
sync._import_recipients = lambda: os._exit(73)
sync.import_from_excel()
"""
    result = subprocess.run(
        [sys.executable, "-B", "-c", script, str(store.path), str(store.sp), str(store.rp)],
        cwd=Path(__file__).resolve().parents[2], capture_output=True, timeout=20,
    )
    assert result.returncode == 73, result.stderr.decode(errors="replace")
    DatabaseManager.reset_instance()
    store.db = DatabaseManager()
    for table, rows in before.items():
        assert [dict(row) for row in store.db.fetch_all(f"SELECT * FROM {table}")] == rows


def test_daily_usage_can_expire_without_erasing_retry_state(store):
    seed(store, "", "")
    store.db.execute("UPDATE senders SET status='L(88)', status_date='2000-01-01'")
    store.sync._import_senders()
    assert entity(store, "senders", "sender@example.test")["status"] is None
    store.db.execute("UPDATE senders SET status='FAILED', status_date='2000-01-01'")
    store.sync._import_senders()
    assert entity(store, "senders", "sender@example.test")["status"] == "FAILED"


def test_database_failure_never_falls_back_to_an_empty_database(store, monkeypatch):
    seed(store)
    original_path = config.DB_PATH
    DatabaseManager.reset_instance()
    def fail(*args):
        raise sqlite3.OperationalError("authoritative store unavailable")
    monkeypatch.setattr(schema, "initialize", fail)
    with pytest.raises(sqlite3.OperationalError, match="authoritative store"):
        DatabaseManager()
    assert config.DB_PATH == original_path
    with sqlite3.connect(original_path) as conn:
        assert conn.execute("SELECT restriction FROM senders").fetchone() == ("NEED_VERIFICATION",)


def test_missing_source_does_not_deactivate_or_partially_import(store):
    seed(store)
    before = dict(entity(store, "senders", "sender@example.test"))
    store.rp.unlink()
    with pytest.raises(FileNotFoundError):
        store.sync.import_from_excel()
    assert dict(entity(store, "senders", "sender@example.test")) == before


def test_full_date_status_header_and_undated_usage_are_preserved(store):
    for header in ("Status", date.today().strftime("%d-%m-%Y")):
        write(store.sp, ["Email", "Password", header], [["sender@example.test", "pw", "792"]])
        store.sync._import_senders()
        assert entity(store, "senders", "sender@example.test")["status"] == "792"


def test_full_synchronization_is_enabled_for_persistent_state(store):
    assert store.db.fetch_one("PRAGMA synchronous")[0] == 2


def legacy_database(path, with_folder=True):
    with sqlite3.connect(path) as conn:
        folder = ", folder TEXT" if with_folder else ""
        conn.execute(f"""CREATE TABLE senders (id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT UNIQUE NOT NULL, password TEXT, status TEXT, rounds_completed INTEGER DEFAULT 0,
            original_row INTEGER, updated_at TEXT{folder})""")
        conn.execute(f"""CREATE TABLE recipients (id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT UNIQUE NOT NULL, status TEXT, original_row INTEGER, updated_at TEXT{folder})""")
        conn.execute("""INSERT INTO senders (id,email,password,status,rounds_completed,original_row,updated_at)
            VALUES (41,'sender@example.test','pw','BLOCKED',7,2,'2026-09-19')""")
        conn.execute("""INSERT INTO recipients (id,email,status,original_row,updated_at)
            VALUES (81,'held@example.test','SEND_UNCONFIRMED',2,'2026-09-19')""")
        conn.execute("INSERT INTO recipients (id,email) VALUES (99,'deleted@example.test')")
        conn.execute("DELETE FROM recipients WHERE id=99")
        conn.execute("CREATE TABLE preserved_history (sender_id INTEGER, note TEXT)")
        conn.execute("INSERT INTO preserved_history VALUES (41,'keep me')")
        if with_folder:
            conn.execute("UPDATE senders SET folder='campaign-a'")
            conn.execute("UPDATE recipients SET folder='campaign-a'")


@pytest.mark.parametrize("with_folder", [True, False])
def test_forward_migration_preserves_ids_history_and_sequence(tmp_path, monkeypatch, with_folder):
    path = tmp_path / "automation.db"
    monkeypatch.setattr(config, "ACTIVE_FOLDER", "campaign-a")
    legacy_database(path, with_folder)
    assert SchemaManager.init_db(str(path)) == str(path)
    assert SchemaManager.init_db(str(path)) == str(path)  # idempotent
    with sqlite3.connect(path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (schema.VERSION,)
        assert conn.execute("SELECT id,restriction,status,rounds_completed,folder FROM senders").fetchone() == (
            41, "BLOCKED", None, 7, "campaign-a")
        assert conn.execute("SELECT id,status FROM recipients").fetchone() == (81, "SEND_UNCONFIRMED")
        assert conn.execute("SELECT * FROM preserved_history").fetchall() == [(41, "keep me")]
        from mail_engine.stats.campaigns import ensure_campaign
        other = ensure_campaign(conn, "campaign-b")
        new_id = conn.execute("INSERT INTO recipients(email,folder,campaign_id) VALUES ('held@example.test','campaign-b',?)", (other,)).lastrowid
        assert new_id > 99
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO recipients(email,folder,campaign_id) VALUES ('HELD@example.test','campaign-a',?)", (ensure_campaign(conn, "campaign-a"),))


def test_interrupted_migration_rolls_back_entire_schema(tmp_path, monkeypatch):
    path = tmp_path / "automation.db"
    legacy_database(path)
    original_create = schema._create_entity
    def fail_second_table(conn, table, name):
        if table == "recipients":
            raise sqlite3.OperationalError("simulated migration interruption")
        original_create(conn, table, name)
    monkeypatch.setattr(schema, "_create_entity", fail_second_table)
    with pytest.raises(sqlite3.OperationalError, match="migration interruption"):
        SchemaManager.init_db(str(path))
    with sqlite3.connect(path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (0,)
        assert "restriction" not in {row[1] for row in conn.execute("PRAGMA table_info(senders)")}
        assert conn.execute("SELECT id,status FROM senders").fetchone() == (41, "BLOCKED")
        assert conn.execute("SELECT id,status FROM recipients").fetchone() == (81, "SEND_UNCONFIRMED")
        assert conn.execute("SELECT * FROM preserved_history").fetchall() == [(41, "keep me")]

    # Recovering from the interruption must allow the same database to migrate.
    monkeypatch.setattr(schema, "_create_entity", original_create)
    SchemaManager.init_db(str(path))
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT id,restriction FROM senders").fetchone() == (41, "BLOCKED")


def test_case_collision_aborts_migration_without_merging_entities(tmp_path):
    path = tmp_path / "automation.db"
    legacy_database(path)
    with sqlite3.connect(path) as conn:
        conn.execute("INSERT INTO recipients(email,folder) VALUES ('HELD@example.test','campaign-a')")
    with pytest.raises(sqlite3.IntegrityError):
        SchemaManager.init_db(str(path))
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT count(*) FROM recipients").fetchone() == (2,)
        assert conn.execute("PRAGMA user_version").fetchone() == (0,)
