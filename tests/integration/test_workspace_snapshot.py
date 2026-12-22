"""desktop.workspace_snapshot against a campaign built by the engine's own import, ledger and sender APIs.
Synthetic addresses only; no browser, no sending."""

from datetime import date, timedelta

import pytest

from desktop import workspace_snapshot as ws
from mail_engine.sender.sender_manager import SenderManager
from mail_engine.stats import DatabaseManager
from mail_engine.stats.batch_ledger import BatchLedger
from tests.integration.test_batch_ledger import dispatch
from tests.integration.test_sender_admin import camp, engine_import, write_csv  # noqa: F401  (fixture)

TODAY = date.today().isoformat()
YESTERDAY = (date.today() - timedelta(days=1)).isoformat()


def ids():
    db = DatabaseManager()
    return {r[1]: r[0] for r in db.fetch_all("SELECT id, email FROM senders")}


def run(batches):
    """One engine run: [(sender_id, recipients, confirmed?)]."""
    db = DatabaseManager()
    with BatchLedger(db) as ledger:
        for sender, size, ok in batches:
            b = ledger.reserve(sender, size)
            dispatch(ledger, b)
            ledger.record_result(b.id, ok)
    return db


def move_last_run_to(db, day):
    rid = db.fetch_one("SELECT id FROM send_runs ORDER BY rowid DESC LIMIT 1")[0]
    stamp = f"{day} 06:00:00"                       # UTC; well inside the local day for UTC-5:30 .. UTC+12
    db.execute("UPDATE send_runs SET started_at=? WHERE id=?", (stamp, rid))
    db.execute("UPDATE send_batches SET created_at=?, finished_at=? WHERE run_id=?", (stamp, stamp, rid))


def test_counts_last_runs_and_problem_lists(camp):
    write_csv(camp / "sender_list.csv", ["Email", "Password", "Status"],
              [[f"{n}@example.test", f"pw-{n}", ""] for n in "abcde"])
    write_csv(camp / "recipient_list.csv", ["Email", "Status"], [[f"r{i}@example.test", ""] for i in range(20)])
    engine_import()
    s = ids()
    db = run([(s["a@example.test"], 3, True), (s["b@example.test"], 4, False)])
    move_last_run_to(db, YESTERDAY)
    run([(s["a@example.test"], 2, True), (s["c@example.test"], 1, False)])
    m = SenderManager()
    m.mark_sender_blocked(s["d@example.test"])
    m.mark_sender_limit_reached(s["e@example.test"], 2)

    snap = ws.build(camp.parent, TODAY)
    t = snap["totals"]
    assert (t["sender_ids"], t["recipients"]) == (5, 20)              # from the list files
    assert t["today_last_run_recipients"] == 3                       # 2 confirmed + 1 unknown outcome
    assert t["previous_day_last_run_recipients"] == 7
    assert (t["last_run_recipients"], t["last_run_confirmed"], t["last_run_unconfirmed"]) == (3, 2, 1)
    assert (t["blocked"], t["limit_reached"], t["other_problems"]) == (1, 1, 0)
    rows = {r["email"]: r for r in snap["senders"]}
    assert rows["a@example.test"]["last_run_recipients"] == 2 and rows["a@example.test"]["today_recipients"] == 2
    if YESTERDAY[:7] == TODAY[:7]:
        assert rows["a@example.test"]["month_recipients"] == 5 and t["month_recipients"] == 10
    assert rows["d@example.test"]["failure_reason"] == "Blocked by Outlook"
    assert rows["e@example.test"]["failure_reason"] == "Daily sending limit reached"
    assert rows["a@example.test"]["last_activity"][:10] == TODAY
    assert [r["email"] for r in ws.problem_list(snap, "blocked")] == ["d@example.test"]
    assert ws.problem_list(snap, "limit_reached", "E@EX")[0]["email"] == "e@example.test"
    assert ws.problem_list(snap, "limit_reached", "nobody") == []


def test_never_run_campaign_and_empty_root(camp, tmp_path):
    snap = ws.build(camp.parent, TODAY)
    assert snap["totals"]["sender_ids"] == 2 and snap["totals"]["last_run_recipients"] == 0
    assert {r["status"] for r in snap["senders"]} == {"new"}
    assert ws.build(tmp_path / "missing", TODAY)["totals"]["sender_ids"] == 0
    assert ws.build("", TODAY)["senders"] == []


def test_payload_is_accepted_by_the_server_and_carries_no_secrets(camp):
    pytest.importorskip("fastapi")
    from server.app import SnapshotIn
    engine_import()
    body = ws.payload(ws.build(camp.parent, TODAY), "2026-12-19T10:00:00+05:30")
    SnapshotIn.model_validate(body)                                  # extra fields would be refused
    text = repr(body)
    assert "pw-a" not in text and "pw-b" not in text and "r0@example.test" not in text


# ------------------------------------------------------------------ dashboard bridge and password access
@pytest.fixture
def qt():
    pytest.importorskip("PySide6")
    from PySide6.QtCore import QCoreApplication
    return QCoreApplication.instance() or QCoreApplication([])


def test_problem_cards_list_and_filter_senders(camp, qt):
    from desktop.reports_bridge import ReportsBridge
    write_csv(camp / "sender_list.csv", ["Email", "Password", "Status"],
              [[f"{n}@example.test", f"pw-{n}", ""] for n in "abc"])
    engine_import()
    s = ids()
    SenderManager().mark_sender_blocked(s["a@example.test"])
    SenderManager().mark_sender_blocked(s["b@example.test"])
    b = ReportsBridge(lambda: str(camp.parent), today=TODAY)
    b.refreshDashboard()
    assert b.dashboard["cards"]["blocked"] == 2 and b.dashboard["cards"]["sender_ids"] == 3
    rows = b.problems("blocked", "")
    assert [r["email"] for r in rows] == ["a@example.test", "b@example.test"]
    assert rows[0]["label"] == "Blocked" and rows[0]["failure_reason"] == "Blocked by Outlook"
    assert "password" not in rows[0] and "pw-a" not in repr(rows)          # the list never carries passwords
    assert [r["email"] for r in b.problems("blocked", "B@")] == ["b@example.test"]
    assert b.problems("limit_reached", "") == [] and b.problems("bogus", "") == []


class Board:
    def __init__(self):
        self.value = ""

    def setText(self, v):
        self.value = v

    def text(self):
        return self.value


def test_password_reveal_needs_reauthentication_and_expires(camp, qt):
    from desktop import credential_bridge as cb
    from desktop.auth_client import AuthError
    now = [1000.0]
    tried = []

    def confirm(pw):
        tried.append(pw)
        if pw != "account-password":
            raise AuthError("invalid_credentials", "Incorrect password.", 401)
    board = Board()
    b = cb.CredentialBridge(lambda: str(camp.parent), confirm, clipboard=board, clock=lambda: now[0])
    assert b.reveal(camp.name, "a@example.test") == "" and not b.unlocked    # masked until confirmed
    assert not b.copyPassword(camp.name, "a@example.test") and board.value == ""
    assert not b.unlock("wrong") and b.message == "Incorrect password."
    assert b.unlock("account-password") and b.unlocked
    assert b.reveal(camp.name, "A@example.test") == "pw-a"
    assert b.reveal(camp.name, "nobody@example.test") == "" and "No saved password" in b.message
    assert b.reveal("..", "a@example.test") == "" and b.reveal("x/y", "a@example.test") == ""
    assert b.copyPassword(camp.name, "b@example.test") and board.value == "pw-b"
    b.copyText("a@example.test")
    assert board.value == "a@example.test"
    now[0] += cb.UNLOCK_SECONDS + 1                                            # access closes after 2 minutes
    assert not b.unlocked and b.reveal(camp.name, "a@example.test") == ""
    b.unlock("account-password")
    b.lock()                                                                   # sign-out closes it at once
    assert not b.unlocked
    signed_out = cb.CredentialBridge(lambda: "", confirm, clipboard=board, clock=lambda: now[0])
    assert not signed_out.unlock("account-password") and tried.count("account-password") == 2
