"""CSV/XLSX report round-trip regressions with isolated test databases."""

import os
import csv
from datetime import datetime

from mail_engine.config import config

from mail_engine.stats.stats_manager import SyncManager
from mail_engine.stats.sqlite_manager import DatabaseManager

TODAY = datetime.now().strftime("%d-%m")

import pytest


@pytest.fixture(autouse=True)
def isolated_store(tmp_path, monkeypatch):
    global _TMP, sm, db
    _TMP = str(tmp_path)
    for name, value in {"DATA_DIR": _TMP, "DB_PATH": os.path.join(_TMP, "automation.db"),
                        "ACTIVE_FOLDER": "test", "SENDER_EXCEL_PATH": "", "RECIPIENT_EXCEL_PATH": ""}.items():
        monkeypatch.setattr(config, name, value)
    DatabaseManager.reset_instance()
    sm, db = SyncManager(), DatabaseManager()
    yield
    db.close_all()
    DatabaseManager.reset_instance()


def check(name, cond, detail=""):
    assert cond, f"{name}: {detail}"


def write_csv(path, rows):
    with open(path, "w", encoding="utf-8", newline="") as f:
        csv.writer(f).writerows(rows)


def read_csv(path):
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        return list(csv.reader(f))


def write_xlsx(path, rows):
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    for r in rows:
        ws.append(r)
    wb.save(path)
    wb.close()


def read_xlsx(path):
    from openpyxl import load_workbook
    wb = load_workbook(path, data_only=True)
    ws = wb.active
    out = []
    for r in range(1, ws.max_row + 1):
        out.append([ws.cell(row=r, column=c).value for c in range(1, ws.max_column + 1)])
    wb.close()
    return out


def set_paths(sender, recipient):
    config.SENDER_EXCEL_PATH = sender
    config.RECIPIENT_EXCEL_PATH = recipient




# ---------------------------------------------------------------------------
# Test 1: Sender CSV round-trip (Bug 2: header refreshed to today's date)
# ---------------------------------------------------------------------------
def test_sender_csv():
    print("\n[Test 1] Sender CSV round-trip + header refresh (Bug 2)")
    sp = os.path.join(_TMP, "sender_list.csv")
    rp = os.path.join(_TMP, "recipient_list.csv")
    # Status header is an OLD date so we can confirm it gets refreshed.
    write_csv(sp, [
        ["Email", "Password", "01-01"],
        ["a@x.com", "pw1", ""],
        ["b@x.com", "pw2", ""],
        ["c@x.com", "pw3", ""],
    ])
    write_csv(rp, [["Email", "status"], ["r@x.com", ""]])
    set_paths(sp, rp)

    sm._import_senders()
    rows = db.fetch_all("SELECT email, original_row FROM senders ORDER BY original_row")
    check("3 senders imported", len(rows) == 3, f"got {len(rows)}")
    check("b@x.com mapped to row 3", any(r["email"] == "b@x.com" and r["original_row"] == 3 for r in rows))

    # Simulate runtime status updates.
    db.execute("UPDATE senders SET status='USED' WHERE email='a@x.com'")
    db.execute("UPDATE senders SET status='PENDING', rounds_completed=2 WHERE email='b@x.com'")
    sm._export_senders()

    out = read_csv(sp)
    check("export: header refreshed to today", out[0][2] == TODAY, f"header={out[0][2]!r}")
    check("export: a@x.com row has USED", out[1][2] == "USED", f"row={out[1]}")
    check("export: b@x.com row has PENDING:2", out[2][2] == "PENDING:2", f"row={out[2]}")
    check("export: c@x.com row blank", out[3][2] == "", f"row={out[3]}")


# ---------------------------------------------------------------------------
# Test 1b: Sender credential mojibake cleanup + Excel-compatible CSV output
# ---------------------------------------------------------------------------
def test_sender_csv_mojibake_cleanup():
    print("\n[Test 1b] Sender CSV mojibake cleanup")
    sp = os.path.join(_TMP, "sender_list.csv")
    rp = os.path.join(_TMP, "recipient_list.csv")
    bad_padding = "\u00c2\u00a0"
    doubled_bad_padding = "\u00c3\u201a\u00c2\u00a0"
    write_csv(sp, [
        ["Email", "Password", TODAY],
        [f"sender@x.com{bad_padding}", f"{bad_padding}pw1", ""],
        [f"{doubled_bad_padding}other@x.com", f"pw{doubled_bad_padding}", ""],
    ])
    write_csv(rp, [["Email", "status"], ["r@x.com", ""]])
    set_paths(sp, rp)

    sm._import_senders()

    imported = db.fetch_all("SELECT email, password FROM senders ORDER BY original_row")
    check("import removes mojibake from email values",
          [row["email"] for row in imported] == ["sender@x.com", "other@x.com"],
          f"got={imported}")
    check("import removes mojibake from password values",
          [row["password"] for row in imported] == ["pw1", "pw"],
          f"got={imported}")

    out = read_csv(sp)
    check("cleanup is persisted to sender CSV",
          out[1][:2] == ["sender@x.com", "pw1"] and out[2][:2] == ["other@x.com", "pw"],
          f"rows={out[1:]}")
    with open(sp, "rb") as f:
        check("CSV is written with a UTF-8 BOM for Excel", f.read(3) == b"\xef\xbb\xbf")


# ---------------------------------------------------------------------------
# Test 2: Sender XLSX round-trip
# ---------------------------------------------------------------------------
def test_sender_xlsx():
    print("\n[Test 2] Sender XLSX round-trip")
    sp = os.path.join(_TMP, "sender_list.xlsx")
    rp = os.path.join(_TMP, "recipient_list.csv")
    write_xlsx(sp, [
        ["Email", "Password", "status"],
        ["x1@x.com", "pw", ""],
        ["x2@x.com", "pw", ""],
    ])
    write_csv(rp, [["Email", "status"], ["r@x.com", ""]])
    set_paths(sp, rp)

    sm._import_senders()
    rows = db.fetch_all("SELECT email FROM senders")
    check("2 senders imported from xlsx", len(rows) == 2, f"got {len(rows)}")

    db.execute("UPDATE senders SET status='BLOCKED' WHERE email='x2@x.com'")
    sm._export_senders()

    out = read_xlsx(sp)
    check("xlsx export: header refreshed to today", out[0][2] == TODAY, f"header={out[0][2]!r}")
    check("xlsx export: x2 row has BLOCKED", out[2][2] == "BLOCKED", f"row={out[2]}")


# ---------------------------------------------------------------------------
# Test 3: Headerless recipient CSV round-trip (Bug 3: off-by-one mapping)
# ---------------------------------------------------------------------------
def test_recipient_headerless():
    print("\n[Test 3] Headerless recipient round-trip (Bug 3)")
    sp = os.path.join(_TMP, "sender_list.csv")
    rp = os.path.join(_TMP, "recipient_list.csv")
    write_csv(sp, [["Email", "Password", "status"], ["s@x.com", "pw", ""]])
    # No header row at all — emails in col 0, status col 1 blank.
    write_csv(rp, [
        ["first@x.com", ""],
        ["second@x.com", ""],
        ["third@x.com", ""],
    ])
    set_paths(sp, rp)

    sm._import_recipients()
    rows = db.fetch_all("SELECT email, original_row FROM recipients ORDER BY original_row")
    check("3 recipients imported", len(rows) == 3, f"got {len(rows)}")
    # File was normalised with a dummy header prepended, so first data row = file row 2.
    first = next((r for r in rows if r["email"] == "first@x.com"), None)
    check("first@x.com mapped to row 2", first is not None and first["original_row"] == 2,
          f"got {first['original_row'] if first else None}")

    db.execute("UPDATE recipients SET status='USED' WHERE email='second@x.com'")
    sm._export_recipients()

    out = read_csv(rp)

    def status_cells(email):
        """Non-empty status cells on the row owning `email` (column-agnostic)."""
        for row in out:
            if row and row[0] == email:
                return [c for c in row[1:] if c]
        return None

    check("export: status landed on second@x.com row",
          status_cells("second@x.com") == [f"USED|{TODAY}"],
          f"cells={status_cells('second@x.com')}")
    check("export: first@x.com row untouched", status_cells("first@x.com") == [],
          f"cells={status_cells('first@x.com')}")
    check("export: third@x.com row untouched", status_cells("third@x.com") == [],
          f"cells={status_cells('third@x.com')}")


# ---------------------------------------------------------------------------
# Test 4: Missing file on export must not crash (Bug 1)
# ---------------------------------------------------------------------------
def test_missing_file_export():
    print("\n[Test 4] Missing file on export is handled (Bug 1)")
    set_paths(os.path.join(_TMP, "nope_sender.csv"), os.path.join(_TMP, "nope_recip.csv"))
    try:
        sm._export_senders()
        sm._export_recipients()
        check("export with missing files did not raise", True)
    except Exception as e:
        check("export with missing files did not raise", False, f"raised {type(e).__name__}: {e}")


# ---------------------------------------------------------------------------
# Test 5: Recipient daily reset — stale-dated status dropped on import
# ---------------------------------------------------------------------------
def test_recipient_daily_reset():
    print("\n[Test 5] Recipient stale status reset on import")
    sp = os.path.join(_TMP, "sender_list.csv")
    rp = os.path.join(_TMP, "recipient_list.csv")
    write_csv(sp, [["Email", "Password", "status"], ["s@x.com", "pw", ""]])
    # Already-processed file: status header is today's date (this is the state
    # export leaves behind). One recipient carries a status stamped with TODAY
    # (should survive as its value), another with an old date (dropped to NULL).
    write_csv(rp, [
        ["Email", TODAY],
        ["keep@x.com", f"USEDX|{TODAY}"],
        ["drop@x.com", "USEDX|01-01"],
    ])
    set_paths(sp, rp)

    sm._import_recipients()
    keep = db.fetch_one("SELECT status FROM recipients WHERE email='keep@x.com'")
    drop = db.fetch_one("SELECT status FROM recipients WHERE email='drop@x.com'")
    # 'USEDX' is not in the reset match list, so today's value is preserved verbatim.
    check("today-stamped status preserved", keep["status"] == "USEDX", f"got {keep['status']!r}")
    check("old-dated status dropped to NULL", drop["status"] is None, f"got {drop['status']!r}")


# ---------------------------------------------------------------------------
# Test 6: Headerless recipient survives repeated import/export cycles
#         (no column growth, no junk rows injected)
# ---------------------------------------------------------------------------
def test_recipient_headerless_stability():
    print("\n[Test 6] Headerless recipient import/export/import stability")
    sp = os.path.join(_TMP, "sender_list.csv")
    rp = os.path.join(_TMP, "recipient_list.csv")
    write_csv(sp, [["Email", "Password", "status"], ["s@x.com", "pw", ""]])
    write_csv(rp, [["a@x.com", ""], ["b@x.com", ""], ["c@x.com", ""]])
    set_paths(sp, rp)

    # Cycle 1
    sm._import_recipients()
    db.execute("UPDATE recipients SET status='USED' WHERE email='b@x.com'")
    sm._export_recipients()
    # Cycle 2 — re-import the file the previous export produced.
    sm._import_recipients()

    rows = db.fetch_all("SELECT email FROM recipients ORDER BY original_row")
    emails = [r["email"] for r in rows]
    check("2nd import keeps exactly 3 recipients", len(emails) == 3, f"got {emails}")
    check("2nd import: all rows are valid emails (no dummy-header row leaked)",
          all(sm._is_valid_email(e) for e in emails), f"emails={emails}")

    out = read_csv(rp)
    valid_data_rows = [r for r in out[1:] if r and sm._is_valid_email(r[0])]
    junk_rows = [r for r in out[1:] if r and r[0] and not sm._is_valid_email(r[0])]
    check("file has exactly 3 data rows", len(valid_data_rows) == 3, f"data={valid_data_rows}")
    check("file has no junk (dummy-header) rows", junk_rows == [], f"junk={junk_rows}")
