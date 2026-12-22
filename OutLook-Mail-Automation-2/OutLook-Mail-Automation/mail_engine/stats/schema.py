"""Forward migration for campaign-scoped, persistent entity identities.

Versions 1 through 3 preserve legacy IDs and data. No campaign database is replaced;
entity and ledger schema changes commit in one forward-migration transaction.
"""

from datetime import date
from pathlib import Path

VERSION = 3


def _create_entity(conn, table, name):
    sender_columns = """
        password TEXT,
        rounds_completed INTEGER DEFAULT 0,
        restriction TEXT CHECK (restriction IN ('BLOCKED', 'NEED_VERIFICATION')),
        restriction_managed INTEGER NOT NULL DEFAULT 0,
        status_date TEXT,
    """ if table == "senders" else ""
    conn.execute(f"""CREATE TABLE {name} (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        email TEXT COLLATE NOCASE NOT NULL,
        folder TEXT NOT NULL DEFAULT '',
        status TEXT,
        {sender_columns}
        original_row INTEGER,
        active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
        source_present INTEGER NOT NULL DEFAULT 1 CHECK (source_present IN (0, 1)),
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(folder, email)
    )""")


def migrate(conn, campaign):
    conn.execute("BEGIN IMMEDIATE")
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version > VERSION:
            raise ValueError(f"Database schema {version} is newer than supported schema {VERSION}")
        if version == VERSION:
            conn.commit()
            return
        if version < 1:
            for table in ("senders", "recipients"):
                columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
                if not columns:
                    _create_entity(conn, table, table)
                    continue
                # Never discard unexpected legacy extensions silently.
                allowed = {"id", "email", "folder", "status", "original_row", "updated_at"}
                if table == "senders":
                    allowed |= {"password", "rounds_completed"}
                if columns - allowed:
                    raise ValueError(f"Unrecognized legacy columns in {table}: {sorted(columns - allowed)}")
                has_sequence = conn.execute("SELECT 1 FROM sqlite_master WHERE name='sqlite_sequence'").fetchone()
                sequence = conn.execute("SELECT seq FROM sqlite_sequence WHERE name = ?", (table,)).fetchone() if has_sequence else None
                objects = conn.execute("""SELECT sql FROM sqlite_master WHERE tbl_name=?
                    AND type IN ('index', 'trigger') AND sql IS NOT NULL""", (table,)).fetchall()
                _create_entity(conn, table, f"{table}_v1")
                names = ["id", "email", "folder", "status", "original_row", "updated_at"]
                expressions = [
                    "id", "trim(email)",
                    "coalesce(nullif(folder, ''), ?)" if "folder" in columns else "?",
                    "CASE WHEN upper(status) IN ('BLOCKED', 'NEED_VERIFICATION') THEN NULL ELSE status END"
                    if table == "senders" else "status",
                    "original_row", "updated_at" if "updated_at" in columns else "CURRENT_TIMESTAMP",
                ]
                if table == "senders":
                    names += ["password", "rounds_completed", "restriction", "status_date"]
                    expressions += [
                        "password", "rounds_completed" if "rounds_completed" in columns else "0",
                        "CASE WHEN upper(status) IN ('BLOCKED', 'NEED_VERIFICATION') THEN upper(status) END",
                        # Unknown legacy dates must not release usage on migration day.
                        "?",
                    ]
                args = (campaign, date.today().isoformat()) if table == "senders" else (campaign,)
                conn.execute(f"INSERT INTO {table}_v1 ({', '.join(names)}) "
                             f"SELECT {', '.join(expressions)} FROM {table}", args)
                conn.execute(f"DROP TABLE {table}")
                conn.execute(f"ALTER TABLE {table}_v1 RENAME TO {table}")
                for (sql,) in objects:
                    conn.execute(sql)
                if sequence:
                    conn.execute("UPDATE sqlite_sequence SET seq=max(seq, ?) WHERE name=?", (sequence[0], table))
            conn.execute("""CREATE TABLE entity_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                entity_type TEXT NOT NULL CHECK (entity_type IN ('senders', 'recipients')),
                entity_id INTEGER NOT NULL,
                folder TEXT NOT NULL,
                action TEXT NOT NULL,
                previous_value TEXT,
                new_value TEXT,
                reason TEXT NOT NULL,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )""")
            for table in ("senders", "recipients"):
                conn.execute(f"CREATE INDEX idx_{table}_status ON {table}(folder, status)")
                conn.execute(f"CREATE INDEX idx_{table}_eligibility ON {table}(folder, active, source_present)")
            conn.execute("CREATE INDEX idx_entity_events_entity ON entity_events(folder, entity_type, entity_id)")
            validate_v1(conn)
        if version < 2:
            from mail_engine.stats.schema_v2 import migrate_v2
            migrate_v2(conn, campaign)
        from mail_engine.stats.schema_v3 import migrate_v3
        migrate_v3(conn)
        conn.execute(f"PRAGMA user_version={VERSION}")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def initialize(conn, db_path, active_folder):
    from mail_engine.stats.database_lock import DatabaseLock
    from mail_engine.stats.migration_safety import guarded_migration
    with DatabaseLock(db_path):
        guarded_migration(conn, db_path, VERSION,
                          lambda: migrate(conn, active_folder or Path(db_path).parent.name))


def validate_v1(conn):
    from mail_engine.stats.migration_safety import integrity_check
    for table in ("senders", "recipients"):
        columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if not {"id", "folder", "email", "active", "source_present"} <= columns:
            raise RuntimeError(f"Migration produced an incomplete {table} schema")
        if conn.execute(f"SELECT 1 FROM {table} WHERE folder IS NULL OR email IS NULL").fetchone():
            raise RuntimeError(f"Migration produced invalid {table} identities")
    if conn.execute("SELECT 1 FROM senders WHERE status IN ('BLOCKED','NEED_VERIFICATION')").fetchone():
        raise RuntimeError("Migration did not separate durable restrictions")
    integrity_check(conn)
