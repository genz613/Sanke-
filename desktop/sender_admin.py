"""Sender management for one campaign folder (Qt-free).

The campaign's sender list file (sender_list.csv/.xlsx) stays the source of truth: add / edit / remove
change that file through the engine's own reader and writer, and the engine reconciles it on its next
import (a removed sender is deactivated there with its history kept). Pause / resume use the engine's
existing `active` flag, which imports never reset, and record an entity_events row like the engine does.
A sender that has never run is imported first with the engine's own import, so it can be paused before
the campaign's first run.

Safety:
- Every change holds the engine's own campaign lock (DatabaseLock), so it is refused while any engine
  run holds the campaign, and no run can start half-way through an edit.
- The list file is copied to <campaign>/backups/ before every write.
- Passwords are written, never returned: list_senders() has no password field.
"""

import shutil
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path

from desktop.reports import DB_NAME, sender_state
from mail_engine.stats.database_lock import DatabaseLock
from mail_engine.stats.stats_manager import SyncManager

LIST_NAMES = ("sender_list.csv", "sender_list.xlsx")
MASK = "********"


class SenderAdminError(ValueError):
    """A refused change, with a message meant for the user."""


class _Files(SyncManager):
    """The engine's file I/O and validation helpers without its database singleton."""

    def __init__(self):  # noqa: D401 - deliberately skips SyncManager.__init__ (no DatabaseManager)
        pass

    def _write_file(self, path, headers, rows):
        """The engine's writer, then restore text starting with "=", which openpyxl stores as an (empty) formula."""
        super()._write_file(path, headers, rows)
        cells = [(r, c, v) for r, row in enumerate([headers, *rows], 1) for c, v in enumerate(row, 1)
                 if isinstance(v, str) and v.startswith("=")]
        if self._is_csv(path) or not cells:
            return
        from openpyxl import load_workbook
        wb = load_workbook(path)
        for r, c, value in cells:
            cell = wb.active.cell(r, c, value)
            cell.data_type = "s"
        wb.save(path)
        wb.close()


_FILES = _Files()


def list_path(campaign_dir):
    found = [Path(campaign_dir) / n for n in LIST_NAMES if (Path(campaign_dir) / n).is_file()]
    if not found:
        raise SenderAdminError("This campaign has no sender list yet. Import one in the setup wizard first.")
    return found[0]


@contextmanager
def _exclusive(campaign_dir):
    try:
        with DatabaseLock(Path(campaign_dir) / DB_NAME):
            yield
    except RuntimeError as exc:
        raise SenderAdminError("The automation is using this campaign right now. Stop it, then try again.") from exc


def _read(path):
    headers, rows = _FILES._read_file(str(path))
    headers = [str(h) for h in headers]
    email_col = _FILES._find_col_index(headers, "email")
    if email_col is None:
        raise SenderAdminError(f"{path.name} has no 'Email' column, so it cannot be edited here.")
    # The engine matches "email" by substring. Never display a credential column
    # or use it as the sender identifier for a desktop edit.
    if any(key in headers[email_col].lower() for key in ("password", "passwd", "pwd")):
        raise SenderAdminError("Choose a sender list with a separate Email column before any email password column.")
    return headers, rows, email_col


def _email_of(row, col):
    return _FILES._clean_sender_credential(row[col]).lower() if col < len(row) else ""


def sender_password(campaign_dir, email):
    """The password the engine would use for this sender, read from the campaign's own sender list.
    Read-only and local; the caller must have re-authenticated the user. Never logged or sent anywhere."""
    headers, rows, col = _read(list_path(campaign_dir))
    pw_col = _FILES._find_col_index(headers, "password")
    i = _find(rows, col, email)
    if pw_col is None or i is None or pw_col >= len(rows[i]):
        raise SenderAdminError("No saved password was found for this sender in the sender list.")
    return str(_FILES._clean_sender_credential(rows[i][pw_col]))


def masked_copy(path, folder):
    """A copy of the sender list with every password column blanked out, for reports."""
    def hide(headers):
        return [i for i, h in enumerate(headers) if any(k in str(h or "").lower() for k in ("pass", "pwd"))]
    target = Path(folder) / path.name
    if path.suffix.lower() == ".csv":
        headers, rows = _FILES._read_file(str(path))
        for row in rows:
            for i in hide(headers):
                if i < len(row) and row[i]:
                    row[i] = MASK
        _FILES._write_file(str(target), headers, rows)
        return target
    from openpyxl import load_workbook
    wb = load_workbook(path)
    for sheet in wb.worksheets:
        for i in hide([c.value for c in sheet[1]]):
            for (cell,) in sheet.iter_rows(min_row=2, min_col=i + 1, max_col=i + 1):
                if cell.value is not None:
                    cell.value = MASK
    wb.save(target)
    wb.close()
    return target


def _find(rows, col, email):
    email = email.strip().lower()
    return next((i for i, r in enumerate(rows) if _email_of(r, col) == email), None)


def _backup(path):
    folder = path.parent / "backups"
    folder.mkdir(exist_ok=True)
    target = folder / f"{path.stem}-{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}{path.suffix}"
    shutil.copy2(path, target)
    return target


def _clean_email(email):
    email = _FILES._clean_sender_credential(email)
    if not _FILES._is_valid_email(email):
        raise SenderAdminError("Enter a valid e-mail address.")
    return email


def _clean_password(password, path):
    password = _FILES._clean_sender_credential(password)
    if not password:
        raise SenderAdminError("Enter the account password.")
    if "\n" in password or "\r" in password:
        raise SenderAdminError("A password cannot contain line breaks.")
    if password.startswith("=") and path.suffix.lower() == ".xlsx":
        # The engine rewrites this file after a run and would turn the password into an empty formula.
        raise SenderAdminError("An Excel list cannot keep a password that starts with '='. "
                               "Save the sender list as sender_list.csv and use that instead.")
    return password


# --------------------------------------------------------------------------- reading
def list_senders(campaign_dir, today=None):
    """[{email, state, in_list}] in list order, then accounts that exist only in the database (removed)."""
    path = list_path(campaign_dir)
    _, rows, col = _read(path)
    states = {}
    db = Path(campaign_dir) / DB_NAME
    if db.is_file():
        with closing(sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=5)) as conn:
            conn.row_factory = sqlite3.Row
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name='senders'").fetchone():
                for s in conn.execute("SELECT email, status, restriction, status_date, active, source_present "
                                      "FROM senders"):
                    states[s["email"].lower()] = (s["email"], sender_state(s, today))
    out, seen = [], set()
    for r in rows:
        email = _email_of(r, col)
        if not email or email in seen:
            continue
        seen.add(email)
        shown, state = states.get(email, (_FILES._clean_sender_credential(r[col]), "new"))
        out.append({"email": shown, "state": state, "in_list": True})
    out += [{"email": shown, "state": state, "in_list": False}
            for key, (shown, state) in states.items() if key not in seen]
    return out


# --------------------------------------------------------------------------- list changes
def add_sender(campaign_dir, email, password):
    email = _clean_email(email)
    with _exclusive(campaign_dir):
        path = list_path(campaign_dir)
        password = _clean_password(password, path)
        headers, rows, col = _read(path)
        if _find(rows, col, email) is not None:
            raise SenderAdminError(f"{email} is already in the sender list.")
        pw_col = _FILES._find_col_index(headers, "password")
        if pw_col is None:
            headers.append("Password")
            pw_col = len(headers) - 1
        row = [""] * len(headers)
        row[col], row[pw_col] = email, password
        _backup(path)
        _FILES._write_file(str(path), headers, rows + [row])


def edit_sender(campaign_dir, email, new_email="", new_password=""):
    """Change the address and/or replace the password. Empty fields are left unchanged."""
    if not new_email.strip() and not new_password:
        raise SenderAdminError("Nothing to change: enter a new address or a new password.")
    with _exclusive(campaign_dir):
        path = list_path(campaign_dir)
        headers, rows, col = _read(path)
        index = _find(rows, col, email)
        if index is None:
            raise SenderAdminError(f"{email} is not in the sender list.")
        row = rows[index]
        if new_email.strip():
            new_email = _clean_email(new_email)
            other = _find(rows, col, new_email)
            if other is not None and other != index:
                raise SenderAdminError(f"{new_email} is already in the sender list.")
            row[col] = new_email
        if new_password:
            pw_col = _FILES._find_col_index(headers, "password")
            if pw_col is None:
                headers.append("Password")
                pw_col = len(headers) - 1
            while len(row) <= pw_col:
                row.append("")
            row[pw_col] = _clean_password(new_password, path)
        _backup(path)
        _FILES._write_file(str(path), headers, rows)


def remove_sender(campaign_dir, email):
    """Delete the row from the list. The engine keeps the account's history and marks it removed."""
    with _exclusive(campaign_dir):
        path = list_path(campaign_dir)
        headers, rows, col = _read(path)
        index = _find(rows, col, email)
        if index is None:
            raise SenderAdminError(f"{email} is not in the sender list.")
        _backup(path)
        if path.suffix.lower() == ".xlsx":
            # The engine's xlsx writer only overwrites cells; delete the sheet row so nothing is left behind.
            from openpyxl import load_workbook
            wb = load_workbook(path)
            wb.active.delete_rows(index + 2)                  # +1 header, +1 one-based
            wb.save(path)
            wb.close()
        else:
            _FILES._write_file(str(path), headers, rows[:index] + rows[index + 1:])


# --------------------------------------------------------------------------- pause / resume
def import_campaign(campaign_dir):
    """Run the engine's own start-of-run import for one campaign, so senders that have never run get rows.

    It is the same SyncManager.import_from_excel() every run starts with (it creates automation.db if
    missing). The engine's config paths are global, so callers must only do this while no run is active;
    the schema step takes the campaign's DatabaseLock and refuses if another process holds it.
    """
    from mail_engine.config import config
    from mail_engine.stats.sqlite_manager import DatabaseManager
    from mail_engine.templates import ContentManager
    campaign_dir = Path(campaign_dir)
    saved = dict(vars(config))                                 # paths and per-folder limits
    try:
        config.set_workspace_root(str(campaign_dir.parent))
        config.set_active_folder(campaign_dir.name)
        DatabaseManager.reset_instance()
        ContentManager.reset_instance()
        try:
            SyncManager().import_from_excel()
        finally:
            DatabaseManager.reset_instance()                   # closes its connections
            ContentManager.reset_instance()
    except RuntimeError as exc:
        raise SenderAdminError("The automation is using this campaign right now. Stop it, then try again.") from exc
    except Exception as exc:  # the engine's own message (duplicates, missing column, ...) is meant for the user
        raise SenderAdminError(f"The campaign lists could not be read: {exc}") from exc
    finally:
        for key, value in saved.items():
            setattr(config, key, value)


def _known(campaign_dir, email):
    db = Path(campaign_dir) / DB_NAME
    if not db.is_file():
        return False
    with closing(sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)) as conn:
        return conn.execute("SELECT 1 FROM senders WHERE lower(email)=lower(?)", (email.strip(),)).fetchone() is not None


def set_paused(campaign_dir, email, paused, reason="changed in Automation.exe", prepare=None):
    """Pause or resume one sender. A sender that has never run is first imported with `prepare`
    (normally import_campaign) so it can be paused before the campaign's first run."""
    db = Path(campaign_dir) / DB_NAME
    if not _known(campaign_dir, email):
        if not paused:
            return False                                       # never imported, so never paused
        if prepare is None:
            raise SenderAdminError("Pause and resume become available after the campaign has run once.")
        prepare(campaign_dir)
    with _exclusive(campaign_dir):
        if not db.is_file():
            raise SenderAdminError("Pause and resume become available after the campaign has run once.")
        with closing(sqlite3.connect(db, timeout=10)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute("SELECT id, active, source_present, campaign_id FROM senders "
                                   "WHERE lower(email)=lower(?)", (email.strip(),)).fetchone()
                if row is None:
                    raise SenderAdminError("This sender is not in the campaign's sender list.")
                if not paused and not row["source_present"]:
                    raise SenderAdminError("Add this sender back to the list before resuming it.")
                if bool(row["active"]) != paused:            # already in the requested state
                    conn.rollback()
                    return False
                conn.execute("UPDATE senders SET active=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                             (0 if paused else 1, row["id"]))
                conn.execute("""INSERT INTO entity_events (entity_type, entity_id, folder, action,
                        previous_value, new_value, reason, campaign_id)
                    VALUES ('senders', ?, ?, ?, ?, ?, ?, ?)""",
                             (row["id"], Path(campaign_dir).name, "paused" if paused else "reactivated",
                              "active" if paused else "inactive", "inactive" if paused else "active",
                              reason, row["campaign_id"]))
                conn.commit()
                return True
            except BaseException:
                if conn.in_transaction:
                    conn.rollback()
                raise


def recorded_results(campaign_dir):
    """Return only the selected file's email and dated cells, in file order."""
    import re

    headers, rows, email = _read(list_path(campaign_dir))
    columns = []
    for index, header in enumerate(headers):
        label = header.strip()
        if re.fullmatch(r"\d{4}-\d\d-\d\d 00:00:00", label):
            label = label[:10]
        if re.fullmatch(r"\d{1,2}-\d{1,2}(?:-\d{4})?|\d{4}-\d\d-\d\d", label):
            columns.append((index, label))
    if not columns:
        return {}
    fields = [{"title": "Sender", "key": "email", "width": 0}]
    fields.extend({"title": label, "key": f"d{i}", "width": 145} for i, label in columns)
    records = []
    for row in rows:
        if len(row) <= email or not str(row[email]).strip():
            continue
        item = {"email": str(row[email]).strip()}
        for i, _ in columns:
            item[f"d{i}"] = str(row[i]) if i < len(row) and row[i] is not None else ""
        records.append(item)
    return {"columns": fields, "rows": records}
