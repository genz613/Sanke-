"""desktop.sender_admin with a synthetic campaign folder, reconciled through the engine's real import.
Synthetic addresses and passwords only; no browser, no sending."""

import csv

import pytest

from desktop import sender_admin as sa
from mail_engine.config import config
from mail_engine.sender.sender_manager import SenderManager
from mail_engine.stats import DatabaseManager
from mail_engine.stats.database_lock import DatabaseLock
from mail_engine.stats.stats_manager import SyncManager
from mail_engine.templates import ContentManager


def write_csv(path, header, rows):
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)


def read_csv(path):
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.reader(f))


@pytest.fixture
def camp(tmp_path, monkeypatch):
    c = tmp_path / "Campaign 1"
    (c / "Body").mkdir(parents=True)
    (c / "synthetic_subjects.txt").write_text("Synthetic subject\n")
    (c / "Body" / "body.md").write_text("Synthetic body\n")
    write_csv(c / "sender_list.csv", ["Email", "Password", "Status"],
              [["a@example.test", "pw-a", ""], ["b@example.test", "pw-b", ""]])
    write_csv(c / "recipient_list.csv", ["Email", "Status"], [[f"r{i}@example.test", ""] for i in range(5)])
    DatabaseManager.reset_instance()
    ContentManager.reset_instance()
    for k, v in {"DB_PATH": str(c / "automation.db"), "ACTIVE_FOLDER": c.name, "DATA_DIR": str(c),
                 "SENDER_EXCEL_PATH": str(c / "sender_list.csv"),
                 "RECIPIENT_EXCEL_PATH": str(c / "recipient_list.csv")}.items():
        monkeypatch.setattr(config, k, v)
    yield c
    DatabaseManager.reset_instance()
    ContentManager.reset_instance()


def engine_import():
    SyncManager().import_from_excel()


def states(camp):
    return {s["email"]: s["state"] for s in sa.list_senders(camp)}


def backups(camp):
    return sorted((camp / "backups").glob("sender_list-*.csv")) if (camp / "backups").exists() else []


def test_list_before_first_run_and_never_exposes_passwords(camp):
    rows = sa.list_senders(camp)
    assert rows == [{"email": "a@example.test", "state": "new", "in_list": True},
                    {"email": "b@example.test", "state": "new", "in_list": True}]
    assert all("password" not in r for r in rows)


def test_add_writes_the_list_with_backup_and_engine_imports_it(camp):
    engine_import()
    sa.add_sender(camp, "  New@Example.test ", "pw-new")
    assert read_csv(camp / "sender_list.csv")[-1][:2] == ["New@Example.test", "pw-new"]
    assert len(backups(camp)) == 1
    engine_import()
    assert states(camp)["New@Example.test"] == "ready"


@pytest.mark.parametrize("email,password,why", [
    ("A@EXAMPLE.TEST", "pw", "already"), ("not-an-email", "pw", "valid e-mail"), ("c@example.test", "  ", "password"),
])
def test_add_refusals_leave_the_file_untouched(camp, email, password, why):
    before = (camp / "sender_list.csv").read_bytes()
    with pytest.raises(sa.SenderAdminError, match=why):
        sa.add_sender(camp, email, password)
    assert (camp / "sender_list.csv").read_bytes() == before and not backups(camp)


def test_edit_replaces_password_or_address(camp):
    sa.edit_sender(camp, "a@example.test", new_password="pw-a2")
    assert read_csv(camp / "sender_list.csv")[1][:2] == ["a@example.test", "pw-a2"]
    sa.edit_sender(camp, "a@example.test", new_email="a2@example.test")
    assert read_csv(camp / "sender_list.csv")[1][:2] == ["a2@example.test", "pw-a2"]
    with pytest.raises(sa.SenderAdminError, match="already"):
        sa.edit_sender(camp, "a2@example.test", new_email="B@example.test")
    with pytest.raises(sa.SenderAdminError, match="Nothing to change"):
        sa.edit_sender(camp, "a2@example.test")


def test_remove_csv_then_engine_keeps_history_as_removed(camp):
    engine_import()
    sa.remove_sender(camp, "B@example.test")
    assert [r[0] for r in read_csv(camp / "sender_list.csv")] == ["Email", "a@example.test"]
    engine_import()
    assert states(camp)["b@example.test"] == "removed"
    assert [s for s in sa.list_senders(camp) if s["email"] == "b@example.test"][0]["in_list"] is False
    event = DatabaseManager().fetch_one("SELECT action FROM entity_events WHERE action='deactivated'")
    assert event is not None


def test_remove_from_xlsx_leaves_no_duplicate_last_row(camp, monkeypatch):
    from openpyxl import Workbook, load_workbook
    (camp / "sender_list.csv").unlink()
    wb = Workbook()
    for r in (["Email", "Password"], ["a@example.test", "pw-a"], ["b@example.test", "pw-b"], ["c@example.test", "pw-c"]):
        wb.active.append(r)
    wb.save(camp / "sender_list.xlsx")
    sa.remove_sender(camp, "a@example.test")
    values = [[c.value for c in row] for row in load_workbook(camp / "sender_list.xlsx").active.iter_rows()]
    assert values == [["Email", "Password"], ["b@example.test", "pw-b"], ["c@example.test", "pw-c"]]


def test_pause_and_resume_use_the_engine_active_flag(camp):
    engine_import()
    assert sa.set_paused(camp, "a@example.test", True) is True
    assert sa.set_paused(camp, "a@example.test", True) is False             # already paused
    assert states(camp)["a@example.test"] == "paused"
    db = DatabaseManager()
    a_id = db.fetch_one("SELECT id FROM senders WHERE email='a@example.test'")[0]
    assert a_id not in SenderManager().get_available_rows()                 # the engine skips it
    engine_import()                                                         # an import does not undo a pause
    assert states(camp)["a@example.test"] == "paused"
    assert sa.set_paused(camp, "a@example.test", False) is True
    assert a_id in SenderManager().get_available_rows()
    actions = [r[0] for r in db.fetch_all("SELECT action FROM entity_events WHERE entity_id=? ORDER BY id", (a_id,))]
    assert actions[-2:] == ["paused", "reactivated"]


def test_resume_of_a_removed_sender_is_refused(camp):
    engine_import()
    sa.set_paused(camp, "b@example.test", True)
    sa.remove_sender(camp, "b@example.test")
    engine_import()
    with pytest.raises(sa.SenderAdminError, match="back to the list"):
        sa.set_paused(camp, "b@example.test", False)


def test_pause_before_first_run_without_an_importer_is_explained(camp):
    with pytest.raises(sa.SenderAdminError, match="has run once"):
        sa.set_paused(camp, "a@example.test", True)


def test_pause_before_first_run_imports_with_the_engine_then_pauses(camp):
    assert not (camp / "automation.db").exists()
    assert sa.set_paused(camp, "a@example.test", False, prepare=sa.import_campaign) is False   # nothing to resume
    assert not (camp / "automation.db").exists()
    assert sa.set_paused(camp, "a@example.test", True, prepare=sa.import_campaign) is True
    assert states(camp) == {"a@example.test": "paused", "b@example.test": "ready"}
    engine_import()                                                          # the run's own import keeps the pause
    db = DatabaseManager()
    a_id = db.fetch_one("SELECT id FROM senders WHERE email='a@example.test'")[0]
    assert a_id not in SenderManager().get_available_rows()
    assert states(camp)["a@example.test"] == "paused"
    # a sender added to the list after the first import is imported again, then paused
    sa.add_sender(camp, "c@example.test", "pw-c")
    assert sa.set_paused(camp, "c@example.test", True, prepare=sa.import_campaign) is True
    assert states(camp)["c@example.test"] == "paused"


def test_import_campaign_restores_the_engine_config(camp, tmp_path):
    config.set_workspace_root(str(tmp_path / "elsewhere"))
    before = dict(vars(config))
    sa.import_campaign(camp)
    assert (camp / "automation.db").is_file()
    assert dict(vars(config)) == before


def test_import_campaign_reports_engine_errors_to_the_user(camp):
    write_csv(camp / "sender_list.csv", ["Email", "Password"], [["a@example.test", "x"], ["a@example.test", "y"]])
    with pytest.raises(sa.SenderAdminError, match="could not be read"):
        sa.set_paused(camp, "a@example.test", True, prepare=sa.import_campaign)


def test_every_change_is_refused_while_an_engine_run_holds_the_campaign(camp):
    engine_import()
    before = (camp / "sender_list.csv").read_bytes()
    with DatabaseLock(camp / "automation.db"):                              # what BatchLedger holds during a run
        for change in (lambda: sa.add_sender(camp, "x@example.test", "pw"),
                       lambda: sa.edit_sender(camp, "a@example.test", new_password="p"),
                       lambda: sa.remove_sender(camp, "a@example.test"),
                       lambda: sa.set_paused(camp, "a@example.test", True)):
            with pytest.raises(sa.SenderAdminError, match="using this campaign"):
                change()
    assert (camp / "sender_list.csv").read_bytes() == before
    assert states(camp)["a@example.test"] == "ready"


def test_list_without_a_sender_file_or_email_column(tmp_path):
    with pytest.raises(sa.SenderAdminError, match="no sender list"):
        sa.list_senders(tmp_path)
    write_csv(tmp_path / "sender_list.csv", ["Name", "Password"], [["x", "y"]])
    with pytest.raises(sa.SenderAdminError, match="no 'Email' column"):
        sa.list_senders(tmp_path)


# ------------------------------------------------------------------ Senders page bridge
def test_bridge_search_filter_and_actions(camp):
    from desktop.senders_bridge import SendersBridge
    engine_import()
    b = SendersBridge(lambda: str(camp.parent))
    b.refresh()
    assert b.campaigns == ["Campaign 1"] and b.counts["all"] == 2 and b.counts["ready"] == 2
    b.setSearch("B@")
    assert [r["email"] for r in b.rows] == ["b@example.test"]
    b.setSearch("")
    assert b.pause("a@example.test") and b.message == "Paused a@example.test." and not b.messageIsError
    b.setFilter("paused")
    assert [r["email"] for r in b.rows] == ["a@example.test"] and b.rows[0]["state_label"] == "Paused"
    b.setFilter("all")
    assert not b.add("a@example.test", "pw") and b.messageIsError and "already" in b.message
    assert b.add("c@example.test", "pw-c") and b.counts["new"] == 1
    assert b.resume("a@example.test") and b.counts["paused"] == 0
    assert b.remove("c@example.test") and b.counts["all"] == 2
    assert all("password" not in r for r in b.rows)


def test_bridge_shows_the_engine_lock_refusal(camp):
    from desktop.senders_bridge import SendersBridge
    engine_import()
    b = SendersBridge(lambda: str(camp.parent))
    b.refresh()
    with DatabaseLock(camp / "automation.db"):
        assert not b.edit("a@example.test", "", "new-pw")
    assert b.messageIsError and "Stop it" in b.message


def test_bridge_signed_out_has_no_campaigns():
    from desktop.senders_bridge import SendersBridge
    b = SendersBridge(lambda: "")
    b.refresh()
    assert b.campaigns == [] and b.rows == [] and b.messageIsError


def test_bridge_pauses_a_new_sender_only_while_the_engine_is_idle(camp):
    from desktop.senders_bridge import SendersBridge
    idle = {"v": False}
    b = SendersBridge(lambda: str(camp.parent), engine_idle=lambda: idle["v"])
    b.refresh()
    assert b.counts["new"] == 2
    assert not b.pause("a@example.test") and b.messageIsError and "Stop the automation" in b.message
    assert not (camp / "automation.db").exists()
    idle["v"] = True
    assert b.pause("a@example.test") and b.message == "Paused a@example.test."
    assert b.counts["paused"] == 1 and b.counts["ready"] == 1 and b.counts["new"] == 0
