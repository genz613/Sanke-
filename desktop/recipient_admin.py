"""Recipient list management for one campaign folder (Qt-free).

Importing appends new, valid, unique addresses. Replacing uses the selected file as the new list.
Both operations back up the previous list and use the engine's own reader and writer.

Exclusion history is preserved: an address the engine's database already knows as removed, held, or
already sent to (a confirmed or unconfirmed batch) is skipped and reported, never re-added.
Every write holds the engine's campaign lock, so nothing changes while a run holds the campaign.
"""

import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from desktop.recipient_browser import malformed_reason, too_long_reason
from desktop.reports import DB_NAME
from desktop.sender_admin import _FILES, SenderAdminError, _backup, _exclusive

LIST_NAMES = ("recipient_list.csv", "recipient_list.xlsx")
IMPORT_SUFFIXES = (".csv", ".xlsx")
SAMPLE = 50                                           # rows listed per problem; counts are always complete


# One error type for both pages: the shared campaign lock raises it too.
RecipientAdminError = SenderAdminError


def list_path(campaign_dir):
    found = [Path(campaign_dir) / n for n in LIST_NAMES if (Path(campaign_dir) / n).is_file()]
    if not found:
        raise RecipientAdminError("This campaign has no recipient list yet. Import one in the setup wizard first.")
    return found[0]


def _read(path, require_header=False):
    try:
        headers, rows = _FILES._read_file(str(path))
    except (OSError, ValueError, KeyError) as exc:
        raise RecipientAdminError(f"{Path(path).name} could not be read: {exc}") from exc
    headers = [str(h) for h in headers]
    col = _FILES._find_col_index(headers, "email")
    # Never infer addresses from a credential column (including "Email Password").
    secret_columns = {i for i, h in enumerate(headers)
                      if "@" not in h and any(k in h.lower() for k in ("password", "passwd", "pwd"))}
    if col in secret_columns or (col is None and secret_columns):
        raise RecipientAdminError("Choose a recipient list with an Email column.")
    if col is None and not require_header:          # headerless list: the first row is data (engine rule)
        col = next((i for i, v in enumerate(headers) if _FILES._is_valid_email(v)), None)
        if col is None:
            col, _ = _FILES._infer_email_col_from_data(rows)
        if col is not None:
            rows, headers = [headers] + rows, None
    if col is None:
        raise RecipientAdminError(f"{Path(path).name} has no 'Email' column and no e-mail addresses.")
    return headers, rows, col


def _scan(rows, col, first_row, strict=False):
    """(valid [(row_no, email)], invalid [(row_no, value)], in-file duplicates [(row_no, email, first_row_no)])."""
    valid, invalid, dupes, seen = [], [], [], {}
    for i, row in enumerate(rows):
        value = str(row[col]).strip() if col < len(row) else ""
        if not value:
            continue
        number = i + first_row
        if not _FILES._is_valid_email(value) or (strict and (malformed_reason(value) or too_long_reason(value))):
            invalid.append((number, value))
        elif value.lower() in seen:
            dupes.append((number, value, seen[value.lower()]))
        else:
            seen[value.lower()] = number
            valid.append((number, value))
    return valid, invalid, dupes


def _excluded(campaign_dir):
    """{lower email: reason} for addresses the engine must not get back, from its own records."""
    db = Path(campaign_dir) / DB_NAME
    if not db.is_file():
        return {}
    out = {}
    with closing(sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=5)) as conn:
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "recipients" not in names:
            return {}
        for email, active, present, status in conn.execute(
                "SELECT email, active, source_present, status FROM recipients"):
            if status not in (None, "", "None", "NaN"):
                out[email.lower()] = "already used or on hold"
            elif not present or not active:
                out[email.lower()] = "removed earlier"
        if {"send_batches", "send_batch_recipients"} <= names:
            for (email,) in conn.execute("""SELECT DISTINCT r.email FROM recipients r
                    JOIN send_batch_recipients m ON m.recipient_id=r.id
                    JOIN send_batches b ON b.id=m.batch_id
                    WHERE b.state IN ('CONFIRMED','UNCONFIRMED','DISPATCH_ARMED')"""):
                out[email.lower()] = "already sent to"
    return out


# --------------------------------------------------------------------------- current list
def list_summary(campaign_dir):
    """Counts and problem rows of the current list, plus the engine's view of it. Never writes."""
    path = list_path(campaign_dir)
    headers, rows, col = _read(path)
    valid, invalid, dupes = _scan(rows, col, 2 if headers is not None else 1)
    excluded = _excluded(campaign_dir)
    reasons = Counter(excluded.get(e.lower()) for _, e in valid)
    return {"file": path.name, "rows": len(valid) + len(invalid) + len(dupes), "valid": len(valid),
            "invalid": len(invalid), "duplicates": len(dupes),
            "excluded": sum(n for r, n in reasons.items() if r), "available": reasons[None],
            "problems": ([{"row": n, "email": v, "issue": "Not a valid address"} for n, v in invalid]
                         + [{"row": n, "email": v, "issue": f"Duplicate of row {f}"} for n, v, f in dupes])[:SAMPLE]}


# --------------------------------------------------------------------------- import
def preview_import(campaign_dir, source, *, replace=False):
    """What importing `source` would do. Never writes anything."""
    result, _, _ = _prepare_import(campaign_dir, source, replace=replace)
    return result


def _prepare_import(campaign_dir, source, *, replace):
    source = Path(source)
    if source.suffix.lower() not in IMPORT_SUFFIXES or not source.is_file():
        raise RecipientAdminError("Choose a .csv or .xlsx file.")
    path = list_path(campaign_dir)
    existing = set()
    if not replace:
        _, cur_rows, cur_col = _read(path)
        existing = {str(r[cur_col]).strip().lower() for r in cur_rows if cur_col < len(r)}
    headers, rows, col = _read(source)
    first_row = 2 if headers is not None else 1
    valid, invalid, dupes = _scan(rows, col, first_row, strict=replace)
    excluded = _excluded(campaign_dir)
    new, already, skipped, selected_rows = [], [], [], []
    for number, email in valid:
        key = email.lower()
        if key in existing:
            already.append((number, email))
        elif key in excluded:
            skipped.append((number, email, excluded[key]))
        else:
            new.append(email)
            if replace:
                selected_rows.append(rows[number - first_row])
    problems = ([{"row": n, "email": v, "issue": "Not a valid address"} for n, v in invalid]
                + [{"row": n, "email": v, "issue": f"Duplicate of row {f} in this file"} for n, v, f in dupes]
                + [{"row": n, "email": v, "issue": f"Skipped: {why}"} for n, v, why in skipped])
    result = {"file": source.name, "new": new, "added": len(new), "already_in_list": len(already),
              "invalid": len(invalid), "duplicates": len(dupes), "excluded": len(skipped),
              "problems": problems[:SAMPLE]}
    if replace:
        result["replace"] = True
        if headers is None:
            width = max(len(r) for r in rows)
            headers = ["Email" if i == col else f"Col{i}" for i in range(width)]
            status_col = next((i for i in range(width) if i != col), None)
            if status_col is not None:
                headers[status_col] = "Status"
    return result, headers, selected_rows


def apply_import(campaign_dir, source):
    """Append the new addresses from `source`. Returns the preview it applied (recomputed under the lock)."""
    with _exclusive(campaign_dir):
        result = preview_import(campaign_dir, source)
        if not result["new"]:
            return result
        path = list_path(campaign_dir)
        headers, rows, col = _read(path)
        if headers is None:                               # headerless list: name the column, as the engine does
            headers = ["Email" if i == col else f"Col{i}" for i in range(max(len(r) for r in rows))]
        width = len(headers)
        _backup(path)
        additions = [["" if i != col else email for i in range(width)] for email in result["new"]]
        _FILES._write_file(str(path), headers, rows + additions)
        return result


def apply_replacement(campaign_dir, source, expected=None):
    """Replace the active list atomically, preserving its format and the campaign database."""
    with _exclusive(campaign_dir):
        path = list_path(campaign_dir)
        result, headers, rows = _prepare_import(campaign_dir, source, replace=True)
        if expected is not None and result != expected:
            raise RecipientAdminError("The replacement preview has changed. Cancel and choose the file again.")
        if not rows:
            raise RecipientAdminError("The replacement file has no valid, available addresses.")
        with TemporaryDirectory(prefix=".recipient-list-", dir=path.parent) as stage:
            staged = Path(stage) / path.name
            _FILES._write_file(str(staged), headers, rows)
            _backup(path)
            staged.replace(path)
        return result
