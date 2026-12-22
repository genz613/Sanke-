"""Immutable campaign identity; folder names and paths are only metadata."""

from pathlib import Path
from uuid import uuid4


def ensure_campaign(conn, folder):
    row = conn.execute("SELECT id FROM campaigns WHERE folder_name=?", (folder,)).fetchone()
    if row:
        return row[0]
    key = str(uuid4())
    conn.execute("INSERT INTO campaigns(id,folder_name) VALUES (?,?)", (key, folder))
    return key


def rename_campaign(conn, campaign_id, folder, path=None):
    """Explicit atomic metadata rename, preserving entity and batch identities."""
    if not folder or not folder.strip():
        raise ValueError("A campaign folder name is required")
    conn.execute("SAVEPOINT campaign_rename")
    try:
        if not conn.execute("SELECT 1 FROM campaigns WHERE id=?", (campaign_id,)).fetchone():
            raise ValueError("Unknown campaign")
        conn.execute("UPDATE campaigns SET folder_name=?, source_path=? WHERE id=?",
                     (folder, path, campaign_id))
        for table in ("senders", "recipients"):
            conn.execute(f"UPDATE {table} SET folder=? WHERE campaign_id=?", (folder, campaign_id))
        # Event folder strings remain historical snapshots.
        conn.execute("RELEASE campaign_rename")
    except BaseException:
        conn.execute("ROLLBACK TO campaign_rename")
        conn.execute("RELEASE campaign_rename")
        raise


def resolve_campaign(conn, db_path, folder):
    """A per-folder database follows its folder when moved/renamed as a unit.

    Shared databases resolve explicit folder metadata. A previously bound home
    database cannot silently become a different campaign merely through config.
    """
    parent = Path(db_path).resolve().parent
    conn.execute("SAVEPOINT campaign_binding")
    try:
        home = conn.execute("SELECT value FROM database_metadata WHERE key='home_campaign_id'").fetchone()
        if home:
            if parent.name != folder:
                raise ValueError("Campaign database path and active folder disagree")
            key = home[0]
            rename_campaign(conn, key, folder, str(parent))
        else:
            existing = conn.execute("SELECT id FROM campaigns").fetchall()
            if parent.name == folder and len(existing) == 1:
                key = existing[0][0]
                rename_campaign(conn, key, folder, str(parent))
            elif parent.name == folder and len(existing) > 1:
                raise ValueError("Shared database requires explicit campaign binding before relocation")
            else:
                key = ensure_campaign(conn, folder)
            if parent.name == folder:
                conn.execute("INSERT INTO database_metadata(key,value) VALUES ('home_campaign_id',?)", (key,))
                conn.execute("UPDATE campaigns SET source_path=? WHERE id=?", (str(parent), key))
        conn.execute("RELEASE campaign_binding")
        return key
    except BaseException:
        conn.execute("ROLLBACK TO campaign_binding")
        conn.execute("RELEASE campaign_binding")
        raise


def bind_campaign(conn, db_path, campaign_id):
    """Operator-selected home for a shared DB; never infer an ambiguous mapping.

    Call with automation stopped, then restart DatabaseManager to discard cached
    location metadata. No entities from other campaigns are merged or deleted.
    """
    parent = Path(db_path).resolve().parent
    conn.execute("SAVEPOINT explicit_binding")
    try:
        rename_campaign(conn, campaign_id, parent.name, str(parent))
        conn.execute("""INSERT INTO database_metadata(key,value) VALUES ('home_campaign_id',?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value""", (campaign_id,))
        conn.execute("RELEASE explicit_binding")
    except BaseException:
        conn.execute("ROLLBACK TO explicit_binding")
        conn.execute("RELEASE explicit_binding")
        raise
