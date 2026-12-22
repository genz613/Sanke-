"""File input/output for the Recipients prototype. The imported file is only ever read, never written.

read_recipients(path) -> (emails, info): CSV/TXT (any common encoding, any common delimiter) or XLSX (first sheet).
The address column is the one headed Email/E-mail/Mail/Address; with no such header, the first column.
Exports are Excel-compatible CSV (UTF-8 with BOM). Cells that Excel would run as a formula are prefixed with '.
"""

import csv
import io
import os
import time
from pathlib import Path

from desktop.recipient_browser import LABELS

HEADER_NAMES = ("email", "e-mail", "email address", "e-mail address", "mail", "address", "recipient")
EXPORTS = {  # file name -> (categories, header)
    "recipients-eligible.csv": (("eligible",), ["Email"]),
    "recipients-invalid.csv": (("malformed", "too_long"), ["Row", "Email", "Category", "Reason"]),
    "recipients-duplicates.csv": (("duplicate",), ["Row", "Email", "Category", "Reason"]),
    "recipients-needs-review.csv": (("typo", "role"), ["Row", "Email", "Category", "Reason"]),
}


class RecipientFileError(Exception):
    pass


def _decode(raw):
    """(text, encoding name). BOMs first, then strict UTF-8, then Windows-1252."""
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw[3:].decode("utf-8", errors="replace"), "UTF-8 (BOM)"
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace"), "UTF-16"
    try:
        return raw.decode("utf-8"), "UTF-8"
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace"), "Windows-1252 (not valid UTF-8)"


def _pick_column(first_row):
    names = [str(c or "").strip().lower() for c in first_row]
    for i, name in enumerate(names):
        if name in HEADER_NAMES:
            return i, True
    return 0, False


def _rows_csv(path):
    text, encoding = _decode(Path(path).read_bytes())
    try:
        dialect = csv.Sniffer().sniff(text[:20000], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    return csv.reader(io.StringIO(text, newline=""), dialect), encoding


def _rows_xlsx(path):
    from openpyxl import load_workbook
    try:
        wb = load_workbook(path, read_only=True, data_only=True)
    except Exception as exc:                          # zip/xml errors from a damaged or renamed file
        raise RecipientFileError(f"{Path(path).name} could not be opened as an Excel file ({type(exc).__name__}).")
    return wb, wb.worksheets[0].iter_rows(values_only=True)


def read_recipients(path):
    """(emails, info). info: file, format, encoding, column, header, rows. Blank lines are skipped."""
    path = Path(path)
    if not path.is_file():
        raise RecipientFileError(f"{path.name} was not found.")
    suffix, wb = path.suffix.lower(), None
    if suffix == ".xlsx":
        wb, rows = _rows_xlsx(path)
        fmt, encoding = "Excel workbook", "—"
    elif suffix in (".csv", ".txt"):
        rows, encoding = _rows_csv(path)
        fmt = "CSV"
    else:
        raise RecipientFileError("Choose a .csv, .txt or .xlsx file.")
    emails, col, header = [], 0, False
    try:
        for n, row in enumerate(rows):
            if n % 250 == 0:
                time.sleep(0)                         # let the window repaint while a big workbook is parsed
            if n == 0:
                col, header = _pick_column(row)
                if header:
                    continue
            if not row or all(c is None or str(c).strip() == "" for c in row):
                continue
            emails.append("" if col >= len(row) or row[col] is None else str(row[col]))
    except csv.Error as exc:
        raise RecipientFileError(f"{path.name} is not a readable CSV file ({exc}).")
    finally:
        if wb is not None:
            wb.close()
    return emails, {"file": path.name, "format": fmt, "encoding": encoding, "column": col + 1,
                    "header": header, "rows": len(emails)}


def _cell(v):
    v = "" if v is None else str(v)
    return "'" + v if v[:1] in ("=", "+", "-", "@", "\t", "\r") else v


def _write_csv(path, header, rows):
    tmp = Path(str(path) + ".tmp")
    with open(tmp, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows([_cell(v) for v in r] for r in rows)
    os.replace(tmp, path)


def export_lists(index, folder, source=None):
    """Write the four export files into folder. Returns {file name: row count}. Never touches the source file."""
    folder = Path(folder)
    if not folder.is_dir():
        raise RecipientFileError("Choose an existing folder for the export.")
    source = Path(source).resolve() if source else None
    if source is not None and any((folder / name).resolve() == source for name in EXPORTS):
        raise RecipientFileError("The imported file has the same name as an export file; choose another folder.")
    counts = {}
    for name, (cats, header) in EXPORTS.items():
        idx = index.rows_in(cats)
        if header == ["Email"]:
            rows = [[index.emails[i]] for i in idx]
        else:
            rows = [[i + 1, index.emails[i], LABELS[index.category[i]], index.reason(i)] for i in idx]
        _write_csv(folder / name, header, rows)
        counts[name] = len(rows)
    return counts


def load_suppression(path):
    """Lower-cased addresses from the local suppression file; empty when it does not exist yet."""
    path = Path(path)
    if not path.is_file():
        return set()
    emails, _ = read_recipients(path)
    return {e.strip().lower() for e in emails if e.strip()}


def save_suppression(path, addresses):
    """Replace the local suppression file atomically (sorted, one address per row)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_csv(path, ["Email"], [[e] for e in sorted(addresses)])
