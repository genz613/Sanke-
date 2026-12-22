"""Entity lifecycle operations. Spreadsheet positions are never identifiers."""

from contextlib import contextmanager
from datetime import date

from mail_engine.config import config

RESTRICTIONS = frozenset({"BLOCKED", "NEED_VERIFICATION"})


def daily_usage(status):
    return bool(status and (status.isdigit() or status.startswith(("L(", "R(", "USED"))))


@contextmanager
def transaction(db, *, immediate=False):
    """Atomic entity change on this thread's connection.

    A bare SAVEPOINT outside a transaction is *deferred*: its first read pins a
    WAL snapshot, and if another connection commits before this one writes, the
    write fails at once with "database is locked" (``busy_timeout`` cannot help
    a stale snapshot) and the update is lost. ``immediate=True`` takes the write
    lock first, so read-then-write logic sees current data and competing writers
    wait their turn instead of failing.

    When the caller is already inside a transaction (an import, or the batch
    ledger's own BEGIN IMMEDIATE) only a savepoint is opened and the outer owner
    keeps responsibility for commit and rollback.
    """
    conn = db.connection_manager.get_conn()
    owns_transaction = immediate and not conn.in_transaction
    if owns_transaction:
        conn.execute("BEGIN IMMEDIATE")  # waits up to busy_timeout; nothing to clean up if it fails
    try:
        # Savepoints also make a combined sender/recipient import atomic.
        conn.execute("SAVEPOINT entity_change")
        try:
            yield conn
            conn.execute("RELEASE entity_change")
        except BaseException:
            conn.execute("ROLLBACK TO entity_change")
            conn.execute("RELEASE entity_change")
            raise
        if owns_transaction:
            conn.execute("COMMIT")
    except BaseException:
        # Never leave a transaction open on this thread's connection.
        if owns_transaction and conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def event(conn, table, entity_id, action, previous, current, reason):
    conn.execute("""INSERT INTO entity_events
        (entity_type, entity_id, folder, action, previous_value, new_value, reason, campaign_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (table, entity_id, config.ACTIVE_FOLDER, action, previous, current, reason,
         conn.execute(f"SELECT campaign_id FROM {table} WHERE id=?", (entity_id,)).fetchone()[0]))


def reactivate(db, table, entity_id, reason):
    if table not in ("senders", "recipients") or not isinstance(reason, str) or not reason.strip():
        raise ValueError("A valid entity type and reactivation reason are required")
    with transaction(db) as conn:
        row = conn.execute(f"SELECT * FROM {table} WHERE id=? AND campaign_id=?",
                           (entity_id, db.campaign_id)).fetchone()
        if row is None:
            raise ValueError("Entity does not belong to the active campaign")
        if not row["source_present"]:
            raise ValueError("Reintroduce the entity in the spreadsheet before reactivation")
        if row["active"]:
            return False
        conn.execute(f"UPDATE {table} SET active=1, updated_at=CURRENT_TIMESTAMP WHERE id=?", (entity_id,))
        event(conn, table, entity_id, "reactivated", "inactive", "active", reason)
        return True


def clear_restriction(db, entity_id, expected, reason):
    if expected not in RESTRICTIONS or not isinstance(reason, str) or not reason.strip():
        raise ValueError("An explicit restriction and resolution reason are required")
    with transaction(db) as conn:
        row = conn.execute("SELECT * FROM senders WHERE id=? AND campaign_id=?",
                           (entity_id, db.campaign_id)).fetchone()
        if row is None:
            raise ValueError("Sender does not belong to the active campaign")
        effective = row["restriction"] or (row["status"] if row["status"] in RESTRICTIONS else None)
        if effective != expected:
            return False
        today = date.today().isoformat()
        status = row["status"] if daily_usage(row["status"]) and row["status_date"] == today else "PENDING"
        conn.execute("""UPDATE senders SET restriction=NULL, restriction_managed=1,
            status=?, status_date=?, updated_at=CURRENT_TIMESTAMP WHERE id=?""",
            (status, today, entity_id))
        event(conn, "senders", entity_id, "restriction_cleared", expected, None, reason)
        return True
