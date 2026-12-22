from mail_engine.stats.sqlite_manager import DatabaseManager
from mail_engine.config import config
import threading
from mail_engine.stats.entities import reactivate
from mail_engine.stats.batch_ledger import UNAVAILABLE_HISTORY


class RecipientManager:
    # Mimic RecipientExcelManager
    _lock = threading.RLock()

    def __init__(self, file_path_ignored=None):
        self.db = DatabaseManager()
        
    def get_batch_recipients(self, batch_size, sender_row_index):
        """
        Retrieves recipients atomically, scoped to the immutable campaign UUID.

        This compatibility API returns stable IDs. Production sending reserves
        through BatchLedger, which also records ownership and batch history.
        """
        active_folder = self.db.campaign_id
        conn = self.db.connection_manager.get_conn()

        try:
            if conn.in_transaction:
                conn.commit()
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                f"""
                SELECT id, email, original_row, campaign_id
                FROM recipients
                WHERE (status IS NULL
                   OR status = ''
                   OR status = 'None'
                   OR status = 'NaN')
                  AND campaign_id = ? AND active=1 AND source_present=1
                  AND reserved_batch_id IS NULL
                  AND {UNAVAILABLE_HISTORY}
                ORDER BY original_row ASC
                LIMIT ?
                """,
                (active_folder, batch_size),
            ).fetchall()

            if not rows:
                conn.commit()
                return [], []

            # TRIPWIRE: the query already filters by folder, so any foreign row
            # here means the isolation invariant was broken upstream. Abort the
            # whole send loudly instead of BCC-ing the wrong people.
            foreign = [row["email"] for row in rows if row["campaign_id"] != active_folder]
            if foreign:
                raise RuntimeError(
                    f"FOLDER ISOLATION VIOLATION: batch for folder '{active_folder}' "
                    f"contained {len(foreign)} recipient(s) from another folder "
                    f"(e.g. {foreign[:3]}). Send aborted."
                )

            ids_to_lock = [row["id"] for row in rows]
            placeholders = ", ".join("?" for _ in ids_to_lock)
            conn.execute(
                f"UPDATE recipients SET status = 'PROCESSING' "
                f"WHERE id IN ({placeholders}) AND campaign_id = ?",
                ids_to_lock + [active_folder],
            )
            conn.commit()

            recipients = [row["email"] for row in rows]
            rows_to_update = [row["id"] for row in rows]
            return recipients, rows_to_update
        except Exception:
            conn.rollback()
            raise

    def get_batch_recipients_payload(self, batch_size, sender_row_index):
        """
        Fetch recipients from DB and return a single newline-separated payload
        ready for one-shot clipboard paste into Outlook BCC.
        """
        recipients, rows_to_update = self.get_batch_recipients(batch_size, sender_row_index)
        if not recipients:
            return "", rows_to_update

        payload = "\n".join(str(email or "").strip() for email in recipients if str(email or "").strip())
        return payload, rows_to_update

    def update_batch_status(self, rows, status):
        """
        Updates status by stable recipient IDs (legacy parameter name: rows).
        Spreadsheet row positions are never accepted as identity.

        When status is None, recipients are released back to the available pool
        by setting their DB status to SQL NULL (not the string 'None').
        """
        if not rows:
            return

        placeholders = ', '.join('?' for _ in rows)

        # When status is None we are releasing recipients (failed/aborted send).
        # Use a dedicated query so the DB column becomes real SQL NULL, which the
        # selection query (WHERE status IS NULL OR status = '') will match.
        if status is None:
            query = f"UPDATE recipients SET status = NULL WHERE id IN ({placeholders}) AND campaign_id = ? AND {UNAVAILABLE_HISTORY} AND reserved_batch_id IS NULL AND (status IS NULL OR status != 'SEND_UNCONFIRMED')"
            self.db.execute(query, tuple(rows) + (self.db.campaign_id,))
            return

        query = f"UPDATE recipients SET status = ? WHERE id IN ({placeholders}) AND campaign_id = ? AND {UNAVAILABLE_HISTORY} AND reserved_batch_id IS NULL AND (status IS NULL OR status != 'SEND_UNCONFIRMED')"
        params = [status] + list(rows) + [self.db.campaign_id]
        self.db.execute(query, tuple(params))

    def reactivate_recipient(self, recipient_id, reason):
        """Restore membership without releasing a hold or confirmed-use status."""
        return reactivate(self.db, "recipients", recipient_id, reason)

    def get_used_count(self):
        query = "SELECT COUNT(*) as count FROM recipients WHERE (status = 'USED' OR status LIKE 'USED%') AND campaign_id = ?"
        res = self.db.fetch_one(query, (self.db.campaign_id,))
        return res['count'] if res else 0
