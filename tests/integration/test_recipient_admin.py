"""desktop.recipient_admin with synthetic campaigns, reconciled through the engine's real import and ledger.
Synthetic addresses only; nothing is sent."""

import pytest
from test_sender_admin import camp, engine_import, read_csv, write_csv  # noqa: F401  (fixture reuse)

from desktop import recipient_admin as ra
from mail_engine.stats import DatabaseManager
from mail_engine.stats.batch_ledger import BatchLedger
from mail_engine.stats.database_lock import DatabaseLock


def source(tmp_path, rows, header=("Email",), name="incoming.csv"):
    path = tmp_path / name
    write_csv(path, list(header) if header else None, rows) if header else path.write_text(
        "\n".join(r[0] for r in rows) + "\n")
    return path


def backups(camp):
    return list((camp / "backups").glob("recipient_list-*")) if (camp / "backups").exists() else []


def test_preview_counts_and_writes_nothing(camp, tmp_path):
    before = (camp / "recipient_list.csv").read_bytes()
    src = source(tmp_path, [["new1@example.test"], ["R1@EXAMPLE.TEST"], ["not-an-address"],
                            ["new1@example.test"], [""], ["new2@example.test"]])
    p = ra.preview_import(camp, src)
    assert (p["added"], p["already_in_list"], p["invalid"], p["duplicates"], p["excluded"]) == (2, 1, 1, 1, 0)
    assert p["new"] == ["new1@example.test", "new2@example.test"]
    assert {(x["row"], x["issue"]) for x in p["problems"]} == {(4, "Not a valid address"),
                                                                (5, "Duplicate of row 2 in this file")}
    assert (camp / "recipient_list.csv").read_bytes() == before and not backups(camp)


def test_apply_appends_keeps_existing_rows_and_engine_accepts_it(camp, tmp_path):
    write_csv(camp / "recipient_list.csv", ["Email", "Status"],
              [[f"r{i}@example.test", "USED" if i == 0 else ""] for i in range(5)])
    before = read_csv(camp / "recipient_list.csv")
    result = ra.apply_import(camp, source(tmp_path, [["new1@example.test"], ["r2@example.test"]]))
    after = read_csv(camp / "recipient_list.csv")
    assert result["added"] == 1 and after[:len(before)] == before          # nothing existing changed or moved
    assert after[len(before):] == [["new1@example.test", ""]]
    assert len(backups(camp)) == 1
    engine_import()                                                        # no duplicate error, new row imported
    db = DatabaseManager()
    assert db.fetch_one("SELECT active FROM recipients WHERE email='new1@example.test'")[0] == 1
    assert db.fetch_one("SELECT status FROM recipients WHERE email='r0@example.test'")[0] == "USED"


def test_nothing_new_writes_nothing(camp, tmp_path):
    before = (camp / "recipient_list.csv").read_bytes()
    assert ra.apply_import(camp, source(tmp_path, [["r1@example.test"]]))["added"] == 0
    assert (camp / "recipient_list.csv").read_bytes() == before and not backups(camp)


def test_exclusion_history_is_never_re_added(camp, tmp_path):
    engine_import()
    db = DatabaseManager()
    sender_id = db.fetch_one("SELECT id FROM senders WHERE email='a@example.test'")[0]
    with BatchLedger(db) as ledger:                                        # r0..r1 are sent and confirmed
        batch = ledger.reserve(sender_id, 2)
        ledger.prepare(batch.id)
        ledger.arm(batch.id)
        ledger.record_result(batch.id, True)
    db.execute("UPDATE recipients SET status='SEND_UNCONFIRMED' WHERE email='r2@example.test'")
    write_csv(camp / "recipient_list.csv", ["Email", "Status"], [["r4@example.test", ""]])
    engine_import()                                                        # r0..r3 are now removed from the list
    p = ra.apply_import(camp, source(tmp_path, [[f"r{i}@example.test"] for i in range(5)] + [["fresh@example.test"]]))
    assert p["new"] == ["fresh@example.test"] and p["excluded"] == 4 and p["already_in_list"] == 1
    reasons = {x["email"]: x["issue"] for x in p["problems"]}
    assert reasons["r0@example.test"] == "Skipped: already sent to"
    assert reasons["r2@example.test"] == "Skipped: already used or on hold"
    assert reasons["r3@example.test"] == "Skipped: removed earlier"
    assert [r[0] for r in read_csv(camp / "recipient_list.csv")[1:]] == ["r4@example.test", "fresh@example.test"]


def test_refused_while_an_engine_run_holds_the_campaign(camp, tmp_path):
    before = (camp / "recipient_list.csv").read_bytes()
    with DatabaseLock(camp / "automation.db"):
        with pytest.raises(ra.RecipientAdminError, match="using this campaign"):
            ra.apply_import(camp, source(tmp_path, [["new1@example.test"]]))
    assert (camp / "recipient_list.csv").read_bytes() == before


def test_summary_validates_the_current_list(camp):
    write_csv(camp / "recipient_list.csv", ["Email"],
              [["r0@example.test"], ["bad address"], ["R0@example.test"], ["r1@example.test"]])
    s = ra.list_summary(camp)
    assert (s["rows"], s["valid"], s["invalid"], s["duplicates"], s["available"]) == (4, 2, 1, 1, 2)
    assert [(x["row"], x["issue"]) for x in s["problems"]] == [(3, "Not a valid address"), (4, "Duplicate of row 2")]


def test_summary_counts_engine_exclusions(camp):
    engine_import()
    DatabaseManager().execute("UPDATE recipients SET status='USED' WHERE email='r3@example.test'")
    s = ra.list_summary(camp)
    assert (s["valid"], s["excluded"], s["available"]) == (5, 1, 4)


def test_headerless_xlsx_source_and_bad_inputs(camp, tmp_path):
    from openpyxl import Workbook
    wb = Workbook()
    for e in ("x1@example.test", "x2@example.test"):
        wb.active.append([e])
    wb.save(tmp_path / "plain.xlsx")
    assert ra.preview_import(camp, tmp_path / "plain.xlsx")["new"] == ["x1@example.test", "x2@example.test"]
    (tmp_path / "notes.txt").write_text("x@example.test")
    with pytest.raises(ra.RecipientAdminError, match=".csv or .xlsx"):
        ra.preview_import(camp, tmp_path / "notes.txt")
    write_csv(tmp_path / "names.csv", ["Name"], [["Synthetic Person"]])
    with pytest.raises(ra.RecipientAdminError, match="no 'Email' column"):
        ra.preview_import(camp, tmp_path / "names.csv")


# ------------------------------------------------------------------ Recipients page bridge
def test_bridge_preview_then_import(camp, tmp_path):
    from desktop.recipients_bridge import RecipientsBridge
    b = RecipientsBridge(lambda: str(camp.parent))
    b.refresh()
    assert b.campaigns == ["Campaign 1"] and b.summary["valid"] == 5
    src = source(tmp_path, [["new1@example.test"], ["oops"]])
    assert b.preview(src.as_uri()) and b.pending["added"] == 1 and b.pending["invalid"] == 1
    assert "new" not in b.pending                                           # addresses stay out of the UI payload
    assert b.confirmImport() and b.summary["valid"] == 6 and not b.pending
    assert "Added 1" in b.message and not b.messageIsError


def test_bridge_reports_refusals(camp, tmp_path):
    from desktop.recipients_bridge import RecipientsBridge
    b = RecipientsBridge(lambda: str(camp.parent))
    b.refresh()
    assert not b.confirmImport()                                            # nothing previewed
    b.preview(source(tmp_path, [["new1@example.test"]]).as_uri())
    with DatabaseLock(camp / "automation.db"):
        assert not b.confirmImport()
    assert b.messageIsError and "Stop it" in b.message


def test_replacement_uses_selected_file_and_retains_history(camp, tmp_path):
    from openpyxl import Workbook

    engine_import()
    db = DatabaseManager()
    db.execute("UPDATE recipients SET status='SEND_UNCONFIRMED' WHERE email='r0@example.test'")
    old_file = camp / "recipient_list.csv"
    sender_file = camp / "sender_list.csv"
    before, senders = old_file.read_bytes(), sender_file.read_bytes()
    src = tmp_path / "replacement.xlsx"
    book = Workbook()
    for row in (["Email"], ["fresh@example.test"], ["r1@example.test"], ["r0@example.test"],
                ["FRESH@example.test"], ["bad address"], ["x" * 65 + "@example.test"]):
        book.active.append(row)
    book.save(src)
    incoming = src.read_bytes()
    p = ra.preview_import(camp, src, replace=True)
    assert (p["added"], p["excluded"], p["duplicates"], p["invalid"]) == (2, 1, 1, 2)
    assert old_file.read_bytes() == before and not backups(camp)
    ra.apply_replacement(camp, src, expected=p)
    assert read_csv(old_file) == [["Email"], ["fresh@example.test"], ["r1@example.test"]]
    assert backups(camp)[0].read_bytes() == before
    assert sender_file.read_bytes() == senders and src.read_bytes() == incoming
    engine_import()
    assert db.fetch_one("SELECT status FROM recipients WHERE email='r0@example.test'")[0] == "SEND_UNCONFIRMED"
    assert db.fetch_one("SELECT active FROM recipients WHERE email='r2@example.test'")[0] == 0
    assert db.fetch_one("SELECT active FROM recipients WHERE email='fresh@example.test'")[0] == 1


def test_replacement_refusals_keep_active_list(camp, tmp_path):
    before = (camp / "recipient_list.csv").read_bytes()
    src = source(tmp_path, [["new@example.test"]])
    p = ra.preview_import(camp, src, replace=True)
    with DatabaseLock(camp / "automation.db"):
        with pytest.raises(ra.RecipientAdminError, match="using this campaign"):
            ra.apply_replacement(camp, src, expected=p)
    source(tmp_path, [["other@example.test"]])
    with pytest.raises(ra.RecipientAdminError, match="preview has changed"):
        ra.apply_replacement(camp, src, expected=p)
    source(tmp_path, [["invalid"]])
    with pytest.raises(ra.RecipientAdminError, match="no valid, available addresses"):
        ra.apply_replacement(camp, src)
    assert (camp / "recipient_list.csv").read_bytes() == before and not backups(camp)


def test_replacement_csv_to_xlsx_is_atomic(camp, tmp_path, monkeypatch):
    from openpyxl import Workbook, load_workbook

    (camp / "recipient_list.csv").unlink()
    path = camp / "recipient_list.xlsx"
    book = Workbook()
    book.active.append(["Email"])
    book.active.append(["old@example.test"])
    book.save(path)
    before = path.read_bytes()
    src = source(tmp_path, [["new@example.test"]])

    def fail_write(*args):
        raise OSError("simulated write failure")

    with monkeypatch.context() as patch:
        patch.setattr(ra._FILES, "_write_file", fail_write)
        with pytest.raises(OSError, match="simulated write failure"):
            ra.apply_replacement(camp, src)
    assert path.read_bytes() == before and not backups(camp)
    ra.apply_replacement(camp, src)
    wb = load_workbook(path, read_only=True)
    assert list(wb.active.values) == [("Email",), ("new@example.test",)]
    wb.close()
    assert not (camp / "recipient_list.csv").exists()
    assert backups(camp)[0].read_bytes() == before
