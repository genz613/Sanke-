"""Forward migration from entity persistence to immutable campaigns and batches."""

from mail_engine.stats.campaigns import ensure_campaign
from mail_engine.stats.migration_safety import integrity_check


def migrate_v2(conn, folder):
    conn.execute("""CREATE TABLE campaigns (
        id TEXT PRIMARY KEY NOT NULL, folder_name TEXT UNIQUE NOT NULL,
        source_path TEXT, active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)),
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    conn.execute("CREATE TABLE database_metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute("""CREATE TRIGGER immutable_campaign_id BEFORE UPDATE OF id ON campaigns
        WHEN NEW.id != OLD.id BEGIN SELECT RAISE(ABORT,'Campaign UUID is immutable'); END""")
    folders = set()
    for table in ("senders", "recipients", "entity_events"):
        folders.update(row[0] for row in conn.execute(f"SELECT DISTINCT folder FROM {table}"))
    for name in sorted(folders or {folder}):
        ensure_campaign(conn, name)
    for table in ("senders", "recipients"):
        sequence = conn.execute("SELECT seq FROM sqlite_sequence WHERE name=?", (table,)).fetchone()
        objects = conn.execute("""SELECT sql FROM sqlite_master WHERE tbl_name=?
            AND type IN ('index','trigger') AND sql IS NOT NULL""", (table,)).fetchall()
        sql = conn.execute("SELECT sql FROM sqlite_master WHERE name=?", (table,)).fetchone()[0]
        # Rebuild only the known v1 uniqueness constraint; preserve all columns.
        if "UNIQUE(folder, email)" not in sql:
            raise ValueError(f"Unexpected v1 identity constraint in {table}")
        definition = sql[sql.index("("):].replace("UNIQUE(folder, email)",
            "campaign_id TEXT NOT NULL REFERENCES campaigns(id), " +
            ("reserved_batch_id TEXT, " if table == "recipients" else "") +
            "UNIQUE(campaign_id, email), UNIQUE(id, campaign_id)")
        conn.execute(f"CREATE TABLE {table}_v2 " + definition)
        columns = [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]
        names = ','.join('"' + name + '"' for name in columns)
        select_names = ','.join('e."' + name + '"' for name in columns)
        conn.execute(f"""INSERT INTO {table}_v2 ({names},campaign_id)
            SELECT {select_names}, c.id FROM {table} e JOIN campaigns c ON c.folder_name=e.folder""")
        if conn.execute(f"SELECT count(*) FROM {table}").fetchone() != conn.execute(f"SELECT count(*) FROM {table}_v2").fetchone():
            raise RuntimeError("Campaign migration lost entities")
        conn.execute(f"DROP TABLE {table}")
        conn.execute(f"ALTER TABLE {table}_v2 RENAME TO {table}")
        for (sql,) in objects:
            conn.execute(sql)
        conn.execute(f"CREATE INDEX idx_{table}_campaign ON {table}(campaign_id,active,source_present,status)")
        if sequence:
            conn.execute("UPDATE sqlite_sequence SET seq=max(seq,?) WHERE name=?", (sequence[0], table))
    conn.execute("ALTER TABLE entity_events ADD COLUMN campaign_id TEXT REFERENCES campaigns(id)")
    conn.execute("""UPDATE entity_events SET campaign_id=(
        SELECT id FROM campaigns WHERE folder_name=entity_events.folder)""")
    statements = [
        """CREATE TABLE campaign_cycles (
            id TEXT PRIMARY KEY NOT NULL, campaign_id TEXT NOT NULL REFERENCES campaigns(id),
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(id,campaign_id), UNIQUE(campaign_id))""",
        """CREATE TABLE send_runs (
            id TEXT PRIMARY KEY NOT NULL, campaign_id TEXT NOT NULL,
            cycle_id TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN ('ACTIVE','FINISHED','INTERRUPTED')),
            started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, ended_at TEXT,
            FOREIGN KEY(cycle_id,campaign_id) REFERENCES campaign_cycles(id,campaign_id),
            UNIQUE(id,campaign_id,cycle_id))""",
        """CREATE TABLE send_batches (
            id TEXT PRIMARY KEY NOT NULL, campaign_id TEXT NOT NULL, cycle_id TEXT NOT NULL,
            run_id TEXT NOT NULL, sender_id INTEGER NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('RESERVED','PREPARED','DISPATCH_ARMED','CONFIRMED','REJECTED','UNCONFIRMED')),
            recipient_count INTEGER NOT NULL CHECK(recipient_count>0),
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, prepared_at TEXT,
            armed_at TEXT, finished_at TEXT, reason TEXT,
            FOREIGN KEY(run_id,campaign_id,cycle_id) REFERENCES send_runs(id,campaign_id,cycle_id),
            FOREIGN KEY(sender_id,campaign_id) REFERENCES senders(id,campaign_id),
            UNIQUE(id,campaign_id))""",
        """CREATE TABLE send_batch_recipients (
            batch_id TEXT NOT NULL, recipient_id INTEGER NOT NULL, campaign_id TEXT NOT NULL,
            email_snapshot TEXT NOT NULL, PRIMARY KEY(batch_id,recipient_id),
            FOREIGN KEY(batch_id,campaign_id) REFERENCES send_batches(id,campaign_id),
            FOREIGN KEY(recipient_id,campaign_id) REFERENCES recipients(id,campaign_id))""",
        """CREATE TABLE send_batch_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, batch_id TEXT NOT NULL REFERENCES send_batches(id),
            previous_state TEXT, new_state TEXT NOT NULL, reason TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""",
        "CREATE INDEX idx_batches_sender ON send_batches(campaign_id,sender_id,state)",
        "CREATE INDEX idx_batches_run ON send_batches(run_id,state)",
        "CREATE INDEX idx_batch_members_recipient ON send_batch_recipients(recipient_id,campaign_id)",
    ]
    for sql in statements:
        conn.execute(sql)
    integrity_check(conn)
