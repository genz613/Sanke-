"""Legacy sender status writes must not lose updates to a stale WAL snapshot.

Temporary SQLite databases and synthetic senders only. ``SenderManager._update_status``
used to open a *deferred* savepoint, so a sibling worker committing between its
SELECT and UPDATE made the UPDATE fail at once with "database is locked" (the
30 s busy_timeout cannot help a stale snapshot) and the status was lost.
"""

from __future__ import annotations

import sqlite3
import threading
import time

import pytest

from mail_engine.config import config
from mail_engine.sender import SenderManager, SenderStatus
from mail_engine.stats import DatabaseManager
from mail_engine.stats.campaigns import ensure_campaign


@pytest.fixture
def manager(tmp_path, monkeypatch):
    DatabaseManager.reset_instance()
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "automation.db"))
    monkeypatch.setattr(config, "ACTIVE_FOLDER", "campaign-a")
    yield SenderManager()
    DatabaseManager.reset_instance()


def add_sender(manager, email, status=SenderStatus.PENDING, original_row=1, rounds=0):
    campaign_id = ensure_campaign(manager.db.connection_manager.get_conn(), "campaign-a")
    return manager.db.execute(
        """INSERT INTO senders (email, password, status, rounds_completed, original_row, folder, campaign_id)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (email, "synthetic-secret", status, rounds, original_row, "campaign-a", campaign_id))


def row(manager, sender_id):
    return dict(manager.db.fetch_one("SELECT * FROM senders WHERE id=?", (sender_id,)))


def events(manager, sender_id, action="restricted"):
    return manager.db.fetch_all(
        "SELECT new_value FROM entity_events WHERE entity_id=? AND action=?", (sender_id, action))


def raw_connection(manager, busy_ms=30000):
    conn = sqlite3.connect(config.DB_PATH, timeout=busy_ms / 1000, isolation_level=None)
    conn.execute(f"PRAGMA busy_timeout={busy_ms}")
    return conn


# --------------------------------------------------- concurrent conflict
def test_sibling_commit_between_the_read_and_the_write_no_longer_loses_the_status(manager):
    target = add_sender(manager, "target@example.test", original_row=1, rounds=4)
    sibling_row = add_sender(manager, "sibling@example.test", original_row=2)
    timing = {}
    started = threading.Event()

    def sibling_write():
        started.set()
        conn = raw_connection(manager)
        conn.execute("BEGIN IMMEDIATE")          # waits for the status write's lock
        conn.execute("UPDATE senders SET status='SIBLING' WHERE id=?", (sibling_row,))
        conn.execute("COMMIT")
        conn.close()
        timing["sibling_done"] = time.monotonic()

    thread = threading.Thread(target=sibling_write)
    real_get_conn = manager.db.connection_manager.get_conn

    class AfterSelect:
        """Starts a sibling writer the instant the status write has read the sender."""
        def __init__(self, real):
            self.real = real

        def __getattr__(self, name):
            return getattr(self.real, name)

        def execute(self, sql, *args):
            result = self.real.execute(sql, *args)
            if sql.lstrip().startswith("SELECT * FROM senders WHERE id=?") and not started.is_set():
                thread.start()
                started.wait(5)
                time.sleep(0.3)                    # give the sibling every chance to commit first
            return result

    manager.db.connection_manager.get_conn = lambda: AfterSelect(real_get_conn())
    try:
        manager.mark_sender_logged_in(target)      # used to raise "database is locked"
        timing["update_done"] = time.monotonic()
    finally:
        manager.db.connection_manager.get_conn = real_get_conn
    thread.join(10)

    assert row(manager, target)["status"] == SenderStatus.LOGGED_IN
    assert row(manager, target)["rounds_completed"] == 4
    assert row(manager, sibling_row)["status"] == "SIBLING"      # the sibling still committed
    assert timing["sibling_done"] >= timing["update_done"]        # it waited its turn
    assert not real_get_conn().in_transaction


def test_many_workers_and_ledger_style_writers_lose_no_status_update(manager):
    workers, rounds, writers = 6, 15, 2
    senders = [add_sender(manager, f"w{i}@example.test", original_row=i + 1, rounds=7) for i in range(workers)]
    noise = [add_sender(manager, f"n{i}@example.test", original_row=100 + i) for i in range(writers)]
    errors, stop = [], threading.Event()

    def worker(sender_id):
        mine = SenderManager()
        try:
            for _ in range(rounds):
                for write in (mine.mark_sender_logged_in, mine.mark_sender_pending, mine.mark_sender_not_logined):
                    write(sender_id)
            mine.mark_sender_logged_in(sender_id)
        except Exception as exc:                      # noqa: BLE001 - the test reports every failure
            errors.append(repr(exc))

    def ledger_like(sender_id):
        conn = raw_connection(manager)
        count = 0
        while not stop.is_set():
            count += 1
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE senders SET status=? WHERE id=?", (f"X{count}", sender_id))
            conn.execute("COMMIT")
            time.sleep(0.002)
        conn.close()

    noisy = [threading.Thread(target=ledger_like, args=(sid,)) for sid in noise]
    pool = [threading.Thread(target=worker, args=(sid,)) for sid in senders]
    for thread in noisy + pool:
        thread.start()
    for thread in pool:
        thread.join(60)
    stop.set()
    for thread in noisy:
        thread.join(10)

    assert errors == []
    for sid in senders:
        assert row(manager, sid)["status"] == SenderStatus.LOGGED_IN
        assert row(manager, sid)["rounds_completed"] == 7


# ------------------------------------------------------------- rollback
def test_a_failed_write_is_reported_and_rolled_back_completely(manager):
    sender = add_sender(manager, "target@example.test", status="120", rounds=3)
    manager.db.execute("""CREATE TRIGGER fail_event BEFORE INSERT ON entity_events
        BEGIN SELECT RAISE(ABORT, 'synthetic audit failure'); END""")

    with pytest.raises(sqlite3.DatabaseError, match="synthetic audit failure"):
        manager.mark_sender_need_verification(sender)

    after = row(manager, sender)
    assert after["restriction"] is None                     # not half-applied
    assert (after["status"], after["rounds_completed"]) == ("120", 3)
    assert events(manager, sender) == []
    assert not manager.db.connection_manager.get_conn().in_transaction
    # The connection is reusable and the same write succeeds once the fault is gone.
    manager.db.execute("DROP TRIGGER fail_event")
    manager.mark_sender_need_verification(sender)
    assert row(manager, sender)["restriction"] == SenderStatus.NEED_VERIFICATION
    assert len(events(manager, sender)) == 1


def test_a_write_that_cannot_get_the_lock_raises_and_leaves_nothing_open(manager):
    sender = add_sender(manager, "target@example.test", status="PENDING", rounds=2)
    manager.db.connection_manager.get_conn().execute("PRAGMA busy_timeout=150")
    holder = raw_connection(manager)
    holder.execute("BEGIN IMMEDIATE")
    try:
        started = time.monotonic()
        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            manager.mark_sender_logged_in(sender)
        assert time.monotonic() - started < 10
        assert not manager.db.connection_manager.get_conn().in_transaction
    finally:
        holder.execute("ROLLBACK")
        holder.close()

    assert row(manager, sender)["status"] == SenderStatus.PENDING     # no partial change
    manager.mark_sender_logged_in(sender)                              # and it recovers
    assert row(manager, sender)["status"] == SenderStatus.LOGGED_IN


def test_inside_an_outer_transaction_the_outer_owner_still_controls_commit_and_rollback(manager):
    sender = add_sender(manager, "target@example.test", status=SenderStatus.PENDING)
    conn = manager.db.connection_manager.get_conn()

    conn.execute("BEGIN IMMEDIATE")
    manager.mark_sender_logged_in(sender)
    assert conn.in_transaction                                         # not committed behind its back
    conn.execute("ROLLBACK")
    assert row(manager, sender)["status"] == SenderStatus.PENDING

    conn.execute("BEGIN IMMEDIATE")
    manager.mark_sender_logged_in(sender)
    conn.execute("COMMIT")
    assert row(manager, sender)["status"] == SenderStatus.LOGGED_IN


# ------------------------------------- verification, counters, audit
def test_verification_restriction_survives_concurrent_status_writes(manager):
    sender = add_sender(manager, "target@example.test", status="240", rounds=5)
    errors = []

    def mark(write):
        try:
            write(sender)
        except Exception as exc:                      # noqa: BLE001
            errors.append(repr(exc))

    mine = SenderManager()
    writers = [mine.mark_sender_need_verification] * 4 + [
        mine.mark_sender_not_logined, mine.mark_sender_pending, mine.mark_sender_failed]
    threads = [threading.Thread(target=mark, args=(write,)) for write in writers]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)

    assert errors == []
    after = row(manager, sender)
    assert after["restriction"] == SenderStatus.NEED_VERIFICATION
    # Whatever order the threads ran in, one restriction event and intact counters.
    assert len(events(manager, sender)) == 1
    assert after["rounds_completed"] == 5
    assert manager.db.fetch_one("SELECT count(*) FROM senders")[0] == 1
    assert manager.get_sender_by_row(sender)[2] == SenderStatus.NEED_VERIFICATION
    assert sender not in manager.get_available_rows() + manager.get_pending_rows()


def test_block_is_not_downgraded_and_counters_and_audit_stay_intact(manager):
    sender = add_sender(manager, "target@example.test", status="360", rounds=9)

    manager.mark_sender_blocked(sender)
    manager.mark_sender_need_verification(sender)
    manager.mark_sender_blocked(sender)

    after = row(manager, sender)
    assert after["restriction"] == SenderStatus.BLOCKED
    assert (after["status"], after["rounds_completed"]) == ("360", 9)
    assert [e["new_value"] for e in events(manager, sender)] == ["BLOCKED"]
    # Operator clearing still works and is audited separately.
    assert manager.unblock_sender(sender, "synthetic operator check") is True
    assert row(manager, sender)["restriction"] is None
    assert len(events(manager, sender, "restriction_cleared")) == 1


def test_status_write_for_an_unknown_sender_changes_nothing(manager):
    sender = add_sender(manager, "target@example.test")

    manager.mark_sender_logged_in(sender + 999)

    assert row(manager, sender)["status"] == SenderStatus.PENDING
    assert not manager.db.connection_manager.get_conn().in_transaction
