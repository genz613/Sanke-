"""desktop.reports against campaign databases built by the engine's own import, ledger and sender APIs.
Synthetic addresses only; no browser, no sending."""

import hashlib
import sqlite3
from datetime import date

import pytest

from desktop import reports
from mail_engine.sender.sender_manager import SenderManager
from mail_engine.stats.batch_ledger import BatchLedger
from tests.integration.test_batch_ledger import dispatch
from tests.integration.test_persistent_entities import entity, store, write  # noqa: F401  (fixture)
from tests.integration.test_sender_accounting import stage, storage_attempt

TODAY = date.today().isoformat()
MONTH = TODAY[:7]
SENDERS = ["a@example.test", "b@example.test", "c@example.test", "d@example.test"]


def seed(store, recipients=12):
    write(store.sp, ["Email", "Password", "Status"], [[e, "pw", ""] for e in SENDERS])
    write(store.rp, ["Email", "Status"], [[f"r{i}@example.test", ""] for i in range(recipients)])
    store.sync.import_from_excel()
    return {e: entity(store, "senders", e)["id"] for e in SENDERS}


def batch(ledger, sender, size, ok):
    b = ledger.reserve(sender, size)
    dispatch(ledger, b)
    ledger.record_result(b.id, ok)


def by_email(rows):
    return {r["email"]: r for r in rows}


def test_confirmed_and_unconfirmed_batches_are_counted_per_sender(store):
    ids = seed(store)
    with BatchLedger(store.db) as ledger:
        batch(ledger, ids["a@example.test"], 3, True)
        batch(ledger, ids["a@example.test"], 2, True)
        batch(ledger, ids["b@example.test"], 4, False)          # Outlook did not confirm
    for period in (("day", TODAY), ("month", MONTH)):
        rows = by_email(reports.sender_report(store.path, period))
        assert rows["a@example.test"]["confirmed_recipients"] == 5
        assert rows["a@example.test"]["confirmed_messages"] == 2
        assert rows["b@example.test"]["confirmed_recipients"] == 0
        assert rows["b@example.test"]["unconfirmed_recipients"] == 4
    t = reports.totals(reports.sender_report(store.path, ("day", TODAY)))
    assert t["confirmed_recipients"] == 5 and t["senders"] == 4
    assert reports.totals(reports.sender_report(store.path, ("day", "2000-01-01")))["confirmed_recipients"] == 0


def test_states_come_from_the_engine_columns(store):
    ids = seed(store)
    manager = SenderManager()
    manager.mark_sender_blocked(ids["a@example.test"])
    manager.mark_sender_limit_reached(ids["b@example.test"], 2)
    manager.mark_sender_used(ids["c@example.test"], 3)
    store.db.execute("UPDATE senders SET active=0 WHERE id=?", (ids["d@example.test"],))
    rows = by_email(reports.sender_report(store.path, ("day", TODAY)))
    assert [rows[e]["state"] for e in SENDERS] == ["blocked", "limit_reached", "completed", "paused"]
    assert rows["a@example.test"]["blocked"] == 1                # restriction event recorded today
    assert rows["b@example.test"]["limit_reached"] == 1          # engine L(..) marker, accounting off
    # A sender dropped from the list is reported as removed, not silently lost.
    write(store.sp, ["Email", "Password", "Status"], [[e, "pw", ""] for e in SENDERS[:3]])
    store.sync.import_from_excel()
    assert by_email(reports.sender_report(store.path, ("day", TODAY)))["d@example.test"]["state"] == "removed"


def test_limit_and_failure_outcomes_from_sender_attempts(store):
    ids = seed(store)
    with BatchLedger(store.db) as ledger:
        _, policy = stage(ledger)
        for n, (email, outcome) in enumerate([("a@example.test", "DAILY_LIMIT"),
                                              ("b@example.test", "LOGIN_FAILED"),
                                              ("c@example.test", "SESSION_FAILED")]):
            attempt = storage_attempt(store, ledger, policy, ids[email], attempt=f"t{n}", day=TODAY)
            store.db.execute("""UPDATE sender_attempts SET state='FINISHED', outcome=?,
                ended_at=CURRENT_TIMESTAMP WHERE id=?""", (outcome, attempt))
    rows = by_email(reports.sender_report(store.path, ("month", MONTH)))
    assert rows["a@example.test"]["limit_reached"] == 1
    assert rows["b@example.test"]["login_failures"] == 1
    assert rows["c@example.test"]["session_failures"] == 1


def test_reports_never_write_to_the_database(store):
    ids = seed(store)
    with BatchLedger(store.db) as ledger:
        batch(ledger, ids["a@example.test"], 2, True)
    store.db.connection_manager.wal_checkpoint()
    before = hashlib.sha256(store.path.read_bytes()).hexdigest()
    reports.sender_report(store.path, ("day", TODAY))
    reports.series(store.path, "month", MONTH)
    reports.recent_activity(store.path)
    assert hashlib.sha256(store.path.read_bytes()).hexdigest() == before


def test_series_and_activity(store):
    ids = seed(store)
    with BatchLedger(store.db) as ledger:
        batch(ledger, ids["a@example.test"], 3, True)
    assert reports.series(store.path, "month", MONTH) == [
        {"bucket": TODAY, "confirmed_recipients": 3, "confirmed_messages": 1, "rejected_batches": 0}]
    assert reports.series(store.path, "year", TODAY[:4])[0]["bucket"] == MONTH
    assert any("confirmed" in a["what"] for a in reports.recent_activity(store.path))


def test_workspace_totals_are_counts_only(tmp_path, store):
    ids = seed(store)
    with BatchLedger(store.db) as ledger:
        batch(ledger, ids["a@example.test"], 3, True)
    root = tmp_path / "root"
    (root / "Campaign 1").mkdir(parents=True)
    store.db.connection_manager.wal_checkpoint()
    (root / "Campaign 1" / "automation.db").write_bytes(store.path.read_bytes())
    t = reports.workspace_totals(root, ("day", TODAY))
    assert t["confirmed_recipients"] == 3 and t["senders"] == 4
    assert all(isinstance(v, int) for v in t.values())          # nothing that could carry an address


def test_missing_or_empty_databases(tmp_path):
    assert reports.campaign_databases(tmp_path / "nope") == []
    (tmp_path / "Empty").mkdir()
    sqlite3.connect(tmp_path / "Empty" / "automation.db").close()
    assert reports.campaign_databases(tmp_path) == [("Empty", tmp_path / "Empty" / "automation.db")]
    assert reports.sender_report(tmp_path / "Empty" / "automation.db", ("day", TODAY)) == []
    assert reports.workspace_totals(tmp_path, ("day", TODAY))["senders"] == 0


@pytest.mark.parametrize("period", [("week", TODAY), ("day", "2026-13-01"), ("month", "2026")])
def test_bad_periods_are_refused(period):
    with pytest.raises(ValueError):
        reports._period(period)


# ------------------------------------------------------------------ Reports page bridge
def campaign_root(tmp_path, store):
    store.db.connection_manager.wal_checkpoint()
    root = tmp_path / "root"
    (root / "Campaign 1").mkdir(parents=True)
    (root / "Campaign 1" / "automation.db").write_bytes(store.path.read_bytes())
    return root


def test_bridge_shows_rows_and_moves_between_periods(tmp_path, store):
    from desktop.reports_bridge import ReportsBridge
    ids = seed(store)
    with BatchLedger(store.db) as ledger:
        batch(ledger, ids["a@example.test"], 3, True)
    root = campaign_root(tmp_path, store)
    b = ReportsBridge(lambda: str(root))
    b.refresh()
    assert b.campaigns == ["Campaign 1"] and b.campaign == "Campaign 1" and b.message == ""
    assert b.summary["confirmed_recipients"] == 3
    a = by_email(b.rows)["a@example.test"]
    assert a["state_label"] == "Ready" and a["failures"] == 0
    b.shift(-1)                                                  # yesterday: nothing confirmed
    assert b.summary["confirmed_recipients"] == 0
    b.setKind("month")
    assert b.periodKind == "month" and b.summary["confirmed_recipients"] == 3
    assert b.series and b.series[-1]["confirmed_recipients"] == 3
    b.shift(-12)
    assert b.summary["confirmed_recipients"] == 0


def test_bridge_without_campaigns_or_signed_out(tmp_path):
    from desktop.reports_bridge import ReportsBridge, _shift_month
    b = ReportsBridge(lambda: "")
    b.refresh()
    assert b.campaigns == [] and b.rows == [] and "simulated" in b.message
    assert _shift_month("2026-01", -1) == "2025-12" and _shift_month("2026-12", 1) == "2027-01"


def test_bridge_reports_an_unreadable_database_without_crashing(tmp_path):
    from desktop.reports_bridge import ReportsBridge
    (tmp_path / "Broken").mkdir()
    (tmp_path / "Broken" / "automation.db").write_bytes(b"not a database at all" * 100)
    b = ReportsBridge(lambda: str(tmp_path))
    b.refresh()
    assert b.rows == [] and "could not be read" in b.message


def test_dashboard_sums_every_campaign_and_pads_the_month(tmp_path, store):
    ids = seed(store)
    with BatchLedger(store.db) as ledger:
        batch(ledger, ids["a@example.test"], 3, True)
        batch(ledger, ids["b@example.test"], 2, False)
    root = campaign_root(tmp_path, store)
    (root / "Campaign 2").mkdir()
    (root / "Campaign 2" / "automation.db").write_bytes((root / "Campaign 1" / "automation.db").read_bytes())
    (root / "Broken").mkdir()
    (root / "Broken" / "automation.db").write_bytes(b"not a database")       # skipped, never crashes
    d = reports.dashboard(root, TODAY)
    assert d["today"]["confirmed_recipients"] == d["month"]["confirmed_recipients"] == 6
    assert d["today"]["unconfirmed_recipients"] == 4 and d["today"]["senders"] == 2 * len(ids)
    assert [x["day"] for x in d["daily"]] == list(range(1, int(TODAY[8:]) + 1))
    assert d["daily"][-1]["value"] == 6 and sum(x["value"] for x in d["daily"]) == 6
    assert {a["campaign"] for a in d["activity"]} == {"Campaign 1", "Campaign 2"}
    assert all(len(a["at"]) == 19 for a in d["activity"])                    # local 'YYYY-MM-DD HH:MM:SS'


def test_dashboard_bridge_is_empty_when_signed_out(tmp_path, store):
    from desktop.reports_bridge import ReportsBridge
    seed(store)
    root = campaign_root(tmp_path, store)
    signed_in = {"root": ""}
    b = ReportsBridge(lambda: signed_in["root"])
    b.refreshDashboard()
    assert b.dashboard == {}
    signed_in["root"] = str(root)
    b.refreshDashboard()
    assert b.dashboard["today"]["senders"] == len(SENDERS) and b.dashboard["daily"]


# ------------------------------------------------------------- dashboard graph (week / month / year)
def test_chart_buckets_cover_the_whole_period():
    label, week = reports.chart_buckets("week", "2026-12-16")               # a Wednesday
    assert [k for k, _ in week] == [f"2026-12-{d}" for d in range(14, 21)] and week[0][1] == "Mon 14"
    assert label == "14 Dec – 20 Dec 2026"
    assert len(reports.chart_buckets("month", "2024-02-10")[1]) == 29          # leap year
    assert reports.chart_buckets("month", "2026-12-31")[1][-1][0] == "2026-12-31"
    _, year = reports.chart_buckets("year", "2026-06-01")
    assert [k for k, _ in year][0] == "2026-01" and year[-1] == ("2026-12", "Dec")
    with pytest.raises(ValueError):
        reports.chart_buckets("day", TODAY)


def test_chart_splits_confirmed_unconfirmed_and_failed(tmp_path, store):
    ids = seed(store)
    with BatchLedger(store.db) as ledger:
        batch(ledger, ids["a@example.test"], 3, True)
        batch(ledger, ids["b@example.test"], 4, False)                        # outcome not proven
        batch(ledger, ids["c@example.test"], 2, "LIMIT_REACHED")              # rejected: never sent
    root = campaign_root(tmp_path, store)
    for kind in ("week", "month", "year"):
        c = reports.chart(root, kind, TODAY)
        assert c["totals"] == {"confirmed": 3, "unconfirmed": 4, "failed": 2, "processed": 9}, kind
        hit = [b for b in c["buckets"] if b["confirmed"] or b["unconfirmed"] or b["failed"]]
        assert len(hit) == 1 and hit[0]["key"] == (TODAY[:7] if kind == "year" else TODAY)
    assert reports.chart(root, "week", "2000-01-05")["totals"]["processed"] == 0
    assert reports.chart(root, "week", TODAY, campaign="Other")["totals"]["processed"] == 0
    assert reports.chart(root, "week", TODAY, campaign="Campaign 1")["totals"]["processed"] == 9
    (root / "Broken").mkdir()
    (root / "Broken" / "automation.db").write_bytes(b"not a database")       # skipped, never crashes
    assert reports.chart(root, "month", TODAY)["totals"]["processed"] == 9


def test_dashboard_bridge_graph_lists_and_export(tmp_path, store, monkeypatch):
    from desktop import reports_bridge
    from desktop.reports_bridge import ReportsBridge
    from mail_engine.sender.sender_manager import SENDER_REPORT_PATH
    ids = seed(store)
    with BatchLedger(store.db) as ledger:
        batch(ledger, ids["a@example.test"], 3, True)
    SenderManager().mark_sender_blocked(ids["b@example.test"])
    root = campaign_root(tmp_path, store)
    source = root / "Campaign 1" / "sender_list.csv"
    write(source, ["Email", "Password", "Status"], [[e, "pw", ""] for e in SENDERS])
    unlocked = False
    b = ReportsBridge(lambda: str(root), today=TODAY, report_unlocked=lambda: unlocked)
    b.refreshDashboard()
    assert b.chart["kind"] == "week" and b.chart["totals"]["confirmed"] == 3
    assert b.chartCampaigns == ["Campaign 1"]
    b.setChartKind("year")
    assert len(b.chart["buckets"]) == 12
    b.shiftChart(-1)
    assert b.chart["label"] == str(int(TODAY[:4]) - 1) and b.chart["totals"]["processed"] == 0
    b.chartToday()
    b.setChartKind("bogus")                                                   # ignored
    assert b.chart["kind"] == "year" and b.chart["totals"]["processed"] == 3

    # Used senders: accounts with recorded activity; problems: blocked / limit / other.
    used = b.usedSenders("")
    assert "a@example.test" in [r["email"] for r in used] and all(r["last_activity"] for r in used)
    assert b.usedSenders("zzz") == []
    assert [r["email"] for r in b.problemRows("all", "")] == ["b@example.test"]
    assert [r["email"] for r in b.problemRows("blocked", "B@")] == ["b@example.test"]
    assert b.problemRows("limit_reached", "") == [] and b.problemRows("bogus", "") == []
    assert all("password" not in r for r in b.problemRows("all", "") + used)  # lists never carry passwords

    # Print and Save Image share the Excel capture and replace a single file.
    destination = root / SENDER_REPORT_PATH
    captures = []
    opened = []

    def capture(workbook, output):
        assert workbook != source and output == destination
        text = workbook.read_text(encoding="utf-8-sig")
        assert SENDERS[0] in text and ",pw," not in text and "********" in text      # passwords never reach the image
        captures.append(workbook)
        output.parent.mkdir(exist_ok=True)
        output.write_bytes(f"capture {len(captures)}".encode())

    monkeypatch.setattr(SenderManager, "capture_sender_sheet", staticmethod(capture))
    monkeypatch.setattr(reports_bridge.os, "startfile", lambda *args: opened.append(args), raising=False)
    before = (root / "Campaign 1" / "automation.db").read_bytes()
    assert "Confirm your account password" in b.saveSenderReport(False)
    assert not destination.parent.exists()
    unlocked = True
    assert "Saved to" in b.saveSenderReport(False)
    assert "for printing" in b.saveSenderReport(True)
    assert list(destination.parent.iterdir()) == [destination]
    assert destination.read_bytes() == b"capture 2"
    assert opened == [(str(destination.parent),), (str(destination), "print")]
    assert "Confirm your account password" in ReportsBridge(lambda: "").saveSenderReport(True)
    assert (root / "Campaign 1" / "automation.db").read_bytes() == before
