from mail_engine.stats.sqlite_manager import DatabaseManager
from mail_engine.config import config
import threading
import os
from datetime import datetime, date
from pathlib import Path
from tempfile import NamedTemporaryFile
from mail_engine.stats.entities import RESTRICTIONS, clear_restriction, event, reactivate, transaction

SENDER_REPORT_PATH = Path("Report") / "Sender Report.png"

class SenderStatus:
    USED = "USED"
    BLOCKED = "BLOCKED"
    LOGGED_IN = "LOGGED_IN"
    PENDING = "PENDING"
    FAILED = "FAILED"
    NOT_LOGINED = "NOT_LOGINED"
    USED_L = "USED-L"
    NEED_VERIFICATION = "NEED_VERIFICATION"

class SenderManager:
    """Queue tokens and all mutation arguments are stable campaign-scoped IDs.

    Method names containing row are compatibility names for existing workers;
    only import/export uses spreadsheet positions.
    """
    # Mimic the interface of SenderExcelManager
    _lock = threading.RLock() # Not strictly needed with DB, but good for safety

    def __init__(self, sender_excel_path_ignored=None):
        # We ignore the path because we use the DB now. 
        # Kept argument for compatibility with existing instantiation calls.
        self.db = DatabaseManager()

    # --------------------------------------------------------------------
    # PUBLIC: Rows the main pass still has to work through
    # --------------------------------------------------------------------
    def get_available_rows(self):
        """Ordered sender rows that still need work in the active folder.

        The main pass picks up every UNFINISHED account, matching the retry
        rule: fresh (NULL/'') + PENDING + the retryable states NOT_LOGINED /
        FAILED / LOGGED_IN. Terminal states (numeric count, L(..), BLOCKED,
        NEED_VERIFICATION) are excluded, so a same-day re-run resumes the
        FAILED accounts instead of skipping them until the retry loop.

        The caller feeds these into a single shared ``SenderRowQueue`` that
        every worker draws from, so rows are handed out on demand instead of
        being split into fixed per-worker batches.
        """
        query = """
            SELECT id
            FROM senders
            WHERE (status IS NULL OR status = '' OR status = 'PENDING' OR status LIKE 'PENDING:%'
                   OR status IN ('NOT_LOGINED', 'FAILED', 'LOGGED_IN'))
              AND campaign_id = ? AND active=1 AND source_present=1 AND restriction IS NULL
            ORDER BY original_row ASC
        """
        rows = self.db.fetch_all(query, (self.db.campaign_id,))
        return [r['id'] for r in rows]

    # --------------------------------------------------------------------
    # PUBLIC: Get specific row
    # --------------------------------------------------------------------
    def get_sender_by_row(self, row_idx):
        """Compatibility name: row_idx is the stable ID returned by the queue."""
        query = "SELECT email, password, COALESCE(restriction, status) AS status FROM senders WHERE id = ? AND campaign_id = ? AND active=1 AND source_present=1"
        res = self.db.fetch_one(query, (row_idx, self.db.campaign_id))
        if res:
            return res['email'], res['password'], res['status'], row_idx
        return None, None, None, row_idx

    # --------------------------------------------------------------------
    # STATUS UPDATES
    # --------------------------------------------------------------------
    def _update_status(self, row_idx, status):
        """Legacy row argument is a stable sender ID, never an Excel row.

        The write lock is taken before the first read (``immediate=True``): a
        deferred savepoint pins a snapshot at the SELECT, and any sibling worker
        committing before the UPDATE made it fail with "database is locked" and
        silently lose the status. Failures still raise, after a full rollback.
        """
        campaign_id = self.db.campaign_id  # resolved (and cached) outside the write lock
        with transaction(self.db, immediate=True) as conn:
            row = conn.execute("SELECT * FROM senders WHERE id=? AND campaign_id=?",
                               (row_idx, campaign_id)).fetchone()
            if row is None:
                return
            if status in RESTRICTIONS:
                restriction = "BLOCKED" if row["restriction"] == "BLOCKED" else status
                conn.execute("""UPDATE senders SET restriction=?, restriction_managed=1,
                    updated_at=CURRENT_TIMESTAMP WHERE id=?""", (restriction, row_idx))
                if row["restriction"] != restriction:
                    event(conn, "senders", row_idx, "restricted", row["restriction"], restriction, "account outcome")
            elif not row["restriction"] and row["status"] not in RESTRICTIONS:
                conn.execute("""UPDATE senders SET status=?, status_date=?, updated_at=CURRENT_TIMESTAMP
                    WHERE id=?""", (status, date.today().isoformat(), row_idx))

    def mark_sender_pending(self, row):
        self._update_status(row, SenderStatus.PENDING)

    def mark_sender_status_with_count(self, row, status_prefix, count=None):
        """
        Mark a sender's status with a calculated recipient count.
        Only two completion markings exist: "120" = success (count),
        "L(120)" = limit reached. No literal 'USED'/'USED-L'/'USED-R' is written.
        """
        from mail_engine.config import config
        
        # Determine the raw count logic
        if count is None:
            if status_prefix == "": # Standard USED logic defaults to max
                calc_count = config.EMAILS_PER_ACCOUNT_MAX * config.BCC_PER_EMAIL_MAX
            else:
                calc_count = 0
        else:
            calc_count = count * config.BCC_PER_EMAIL_MAX

        # Format the final status string
        if status_prefix == "":
            final_status = str(calc_count)
        else:
            final_status = f"{status_prefix}({calc_count})"
            
        self._update_status(row, final_status)

    def mark_sender_used(self, row, count=None):
        """Legacy wrapper - corresponds to empty prefix (just the number)"""
        self.mark_sender_status_with_count(row, "", count)


    def mark_sender_limit_reached(self, row, count=None):
        """Recipients reached before the limit stopped the account.

        ``count`` is the number of messages confirmed sent, excluding the one
        Outlook rejected. It is multiplied by the day's max BCC size, exactly
        like the success marker, so both numbers in the status column mean
        recipients rather than one meaning messages and the other recipients.
        """
        self.mark_sender_status_with_count(row, "L", count)

    def mark_sender_logged_in(self, row):
        self._update_status(row, SenderStatus.LOGGED_IN)

    def mark_sender_not_logined(self, row):
        self._update_status(row, SenderStatus.NOT_LOGINED)

    def mark_sender_blocked(self, row):
        self._update_status(row, SenderStatus.BLOCKED)

    def mark_sender_need_verification(self, row):
        """Account hit Microsoft's 'prove you're human' challenge (can't be
        auto-solved). Durable until an explicit verification requeue."""
        self._update_status(row, SenderStatus.NEED_VERIFICATION)

    def requeue_verified_senders(self, rows=None):
        """Explicit manual-verification requeue. Inputs and output are sender IDs.

        The legacy ``rows`` parameter name is retained for callers. No spreadsheet
        position is used for selection. Inactive entities need separate reactivation.
        """
        requested = None
        if rows is not None:
            try:
                requested = sorted({int(value) for value in rows})
            except (TypeError, ValueError) as exc:
                raise ValueError("Expected stable sender IDs, not original-row positions") from exc
            if not requested:
                return []
        with transaction(self.db) as conn:
            matches = conn.execute("""SELECT id FROM senders WHERE campaign_id=?
                AND active=1 AND source_present=1
                AND COALESCE(restriction, status)='NEED_VERIFICATION' ORDER BY original_row""",
                (self.db.campaign_id,)).fetchall()
            ids = []
            for item in matches:
                entity_id = item["id"]
                if requested is not None and entity_id not in requested:
                    continue
                clear_restriction(self.db, entity_id, "NEED_VERIFICATION", "operator confirmed manual verification")
                status = conn.execute("SELECT status FROM senders WHERE id=?", (entity_id,)).fetchone()[0]
                if status == "PENDING":
                    ids.append(entity_id)
            return ids

    def requeue_verified_sender(self, sender_id, reason):
        return clear_restriction(self.db, sender_id, "NEED_VERIFICATION", reason)

    def unblock_sender(self, sender_id, reason):
        return clear_restriction(self.db, sender_id, "BLOCKED", reason)

    def reactivate_sender(self, sender_id, reason):
        return reactivate(self.db, "senders", sender_id, reason)

    def mark_sender_failed(self, row):
        # Guard: Don't overwrite terminal statuses
        curr = self.db.fetch_one(
            "SELECT COALESCE(restriction, status) AS status FROM senders WHERE id = ? AND campaign_id = ?",
            (row, self.db.campaign_id),
        )
        if curr and curr['status']:
            s = curr['status']
            if s in (SenderStatus.BLOCKED, SenderStatus.NEED_VERIFICATION) \
               or s.startswith("L(") or s.startswith("R(") or s.isdigit():

                return

        self._update_status(row, SenderStatus.FAILED)

    # --------------------------------------------------------------------
    # REPORTING / RETRY
    # --------------------------------------------------------------------
    def get_pending_rows(self):
        # Retry rule: keep retrying any account that has NOT finished. The only
        # states the retry loop ignores are the terminal ones — USED family
        # (USED / numeric count / USED-L / L(..) / USED-R / R(..)) and BLOCKED.
        # Everything else is treated as unfinished work and retried, including:
        #   FAILED     — a previous attempt failed; try it again
        #   LOGGED_IN  — logged in but crashed before finishing the send
        #   PENDING / NOT_LOGINED / PENDING:<round>
        # (The 5-loop cap + final sweep in engine.py bound how many times a
        # still-failing account is attempted, so this is not an infinite loop.)
        query = """
            SELECT id FROM senders
            WHERE (status IN ('PENDING', 'NOT_LOGINED', 'FAILED', 'LOGGED_IN')
               OR status LIKE 'PENDING:%')
              AND campaign_id = ? AND active=1 AND source_present=1 AND restriction IS NULL
        """
        rows = self.db.fetch_all(query, (self.db.campaign_id,))
        return [r['id'] for r in rows]

    def get_deferred_retry_rows(self):
        """
        Return sender rows that failed login during the initial folder pass.

        This is the dedicated first retry for login failures.  ``FAILED`` rows
        are handled by ``get_pending_rows`` in the bounded main retry loop;
        ``NEED_VERIFICATION`` remains excluded until an operator explicitly
        calls ``requeue_verified_senders`` after manual verification.
        """
        query = """
            SELECT id FROM senders
            WHERE status = 'NOT_LOGINED'
              AND campaign_id = ? AND active=1 AND source_present=1 AND restriction IS NULL
            ORDER BY original_row ASC
        """
        rows = self.db.fetch_all(query, (self.db.campaign_id,))
        return [r['id'] for r in rows]


    def get_used_accounts(self):
        # Terminal "sent" states: numeric count, L(count), or legacy R(count).
        query = """SELECT email FROM senders WHERE (CAST(COALESCE(restriction, status) AS INTEGER) > 0
            OR COALESCE(restriction, status) LIKE 'L(%' OR COALESCE(restriction, status) LIKE 'R(%') AND campaign_id = ?"""
        rows = self.db.fetch_all(query, (self.db.campaign_id,))
        return [r['email'] for r in rows]

    def get_limit_reached_accounts(self):
        query = "SELECT email FROM senders WHERE COALESCE(restriction, status) LIKE 'L(%' AND campaign_id = ?"
        rows = self.db.fetch_all(query, (self.db.campaign_id,))
        return [r['email'] for r in rows]

    def get_failed_accounts(self):
        query = "SELECT email FROM senders WHERE COALESCE(restriction, status) = 'FAILED' AND campaign_id = ?"
        rows = self.db.fetch_all(query, (self.db.campaign_id,))
        return [r['email'] for r in rows]

    def get_not_logined_accounts(self):
        query = "SELECT email FROM senders WHERE COALESCE(restriction, status) = 'NOT_LOGINED' AND campaign_id = ?"
        rows = self.db.fetch_all(query, (self.db.campaign_id,))
        return [r['email'] for r in rows]

    def get_blocked_accounts(self):

        query = "SELECT email FROM senders WHERE COALESCE(restriction, status) = 'BLOCKED' AND campaign_id = ?"
        rows = self.db.fetch_all(query, (self.db.campaign_id,))
        return [r['email'] for r in rows]

    def get_need_verification_accounts(self):
        query = "SELECT email FROM senders WHERE COALESCE(restriction, status) = 'NEED_VERIFICATION' AND campaign_id = ?"
        rows = self.db.fetch_all(query, (self.db.campaign_id,))
        return [r['email'] for r in rows]

    # --------------------------------------------------------------------
    # EXCEL SCREENSHOT
    # --------------------------------------------------------------------
    @staticmethod
    def capture_sender_sheet(source, destination):
        """Save the populated range of the first sender sheet as a PNG, without its password columns."""
        import time

        import pythoncom
        import pywintypes
        import win32clipboard
        import win32com.client as win32
        import win32process
        from PIL import ImageGrab

        source, destination = Path(source).resolve(), Path(destination)
        if not source.is_file():
            raise FileNotFoundError(source)

        pythoncom.CoInitialize()
        excel = workbook = None
        try:
            excel = win32.DispatchEx("Excel.Application")
            excel.DisplayAlerts = False
            excel.EnableEvents = False
            excel.AutomationSecurity = 3  # Disable macros in files opened programmatically.
            workbook = excel.Workbooks.Open(str(source), UpdateLinks=0, ReadOnly=True)
            sheet = workbook.Sheets(1)
            sheet.Activate()
            last_row = min(sheet.Cells(sheet.Rows.Count, "A").End(-4162).Row + 4, sheet.Rows.Count)
            last_col = sheet.Cells(1, sheet.Columns.Count).End(-4159).Column
            target_range = sheet.Range(sheet.Cells(1, 1), sheet.Cells(last_row, last_col))
            for col in range(1, last_col + 1):
                if any(word in str(sheet.Cells(1, col).Value or "").lower() for word in ("pass", "pwd")):
                    sheet.Columns(col).Hidden = True  # Read-only copy in Excel; the file is not changed.

            before = win32clipboard.GetClipboardSequenceNumber()
            excel_pid = win32process.GetWindowThreadProcessId(excel.Hwnd)[1]
            for attempt in range(3):
                try:
                    target_range.CopyPicture(Format=2)  # xlBitmap
                    break
                except pywintypes.com_error:
                    if attempt == 2:
                        raise
                    time.sleep(0.2)
            image = None
            owner = None
            try:
                for _ in range(20):
                    current = win32clipboard.GetClipboardOwner()
                    if (current and win32clipboard.GetClipboardSequenceNumber() != before
                            and win32process.GetWindowThreadProcessId(current)[1] == excel_pid):
                        owner = current
                        candidate = ImageGrab.grabclipboard()
                        if candidate is not None and not isinstance(candidate, list):
                            image = candidate
                            break
                    time.sleep(0.1)
            finally:
                if owner:
                    try:
                        win32clipboard.OpenClipboard()
                        try:
                            if win32clipboard.GetClipboardOwner() == owner:
                                win32clipboard.EmptyClipboard()
                        finally:
                            win32clipboard.CloseClipboard()
                    except pywintypes.error:
                        pass  # Another app may have opened the clipboard in the meantime.
            if image is None:
                raise RuntimeError("Excel did not return a screenshot.")
        finally:
            try:
                if workbook is not None:
                    workbook.Close(False)
            finally:
                try:
                    if excel is not None:
                        excel.Quit()
                finally:
                    pythoncom.CoUninitialize()

        destination.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=destination.parent, suffix=".tmp", delete=False) as output:
            temporary = Path(output.name)
        try:
            image.save(temporary, format="PNG")
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)

    def Screen_sort_saver(self, destination=None):
        source = Path(config.SENDER_EXCEL_PATH)
        if not source.is_file():
            return
        if destination is None:
            timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
            folder_name = os.path.basename(config.DATA_DIR)
            destination = Path.home() / "Desktop" / f"{folder_name}_{timestamp}.png"
        try:
            self.capture_sender_sheet(source, destination)
        except Exception as e:
            print(f"\n❌ Failed to save Excel screen sort: {e}")

