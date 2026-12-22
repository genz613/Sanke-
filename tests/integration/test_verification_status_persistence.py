"""A verification outcome must persist as the existing NEED_VERIFICATION status.

Synthetic accounts, a temporary database and a fake Login only: no browser, no
credentials, no recipients. The real OutlookHandler and SenderManager run, so
this covers classification -> Failed Checker record -> durable restriction ->
exclusion from every queue, without a second status mechanism.
"""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from mail_engine.automation import campaign_manager
from mail_engine.config import config
from mail_engine.sender import SenderManager, SenderStatus
from mail_engine.stats import DatabaseManager
from mail_engine.stats.campaigns import ensure_campaign


@pytest.fixture
def manager(tmp_path, monkeypatch):
    DatabaseManager.reset_instance()
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "automation.db"))
    monkeypatch.setattr(config, "ACTIVE_FOLDER", "campaign-a")
    yield SenderManager()
    DatabaseManager.reset_instance()


def add_sender(manager, email, status, original_row, rounds=0):
    campaign_id = ensure_campaign(manager.db.connection_manager.get_conn(), "campaign-a")
    return manager.db.execute(
        """INSERT INTO senders (email, password, status, rounds_completed, original_row, folder, campaign_id)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (email, "synthetic-secret", status, rounds, original_row, "campaign-a", campaign_id))


def fake_login(*, blocked=False, verification=False, kind=None):
    class FakeLogin:
        def __init__(self, driver):
            self.account_blocked = blocked
            self.needs_verification = verification
            self.verification_kind = kind

        def outlook_login(self, email, password):
            return False

    return FakeLogin


def run_failed_login(monkeypatch, manager, sender_id, login):
    monkeypatch.setattr(campaign_manager, "Login", login)
    handler = campaign_manager.OutlookHandler(driver=Mock(), sender_excel_path="unused")
    sent = Mock(side_effect=AssertionError("a restricted account must never reach sending"))
    monkeypatch.setattr(handler, "_perform_email_sending", sent)
    assert handler.process_account(sender_id) is False
    sent.assert_not_called()
    return handler


def sender_row(manager, sender_id):
    return dict(manager.db.fetch_one("SELECT * FROM senders WHERE id=?", (sender_id,)))


def captured_classification(failed_dir):
    records = sorted(failed_dir.glob("*/link.txt"))
    assert len(records) == 1
    text = records[0].read_text(encoding="utf-8")
    line = next(l for l in text.splitlines() if l.startswith("failure_classification:"))
    return line.split(":", 1)[1].strip(), text


@pytest.mark.parametrize("kind", ["human", "otp", "security_info"])
def test_verification_is_persisted_and_the_account_leaves_every_queue(monkeypatch, manager, failed_dir, kind):
    # An account that already has today's counters and sibling rows around it.
    target = add_sender(manager, "target@example.test", "120", 2, rounds=3)
    other = add_sender(manager, "other@example.test", SenderStatus.PENDING, 3)
    fresh = add_sender(manager, "fresh@example.test", None, 4)
    before = sender_row(manager, target)

    run_failed_login(monkeypatch, manager, target, fake_login(verification=True, kind=kind))

    after = sender_row(manager, target)
    assert after["restriction"] == SenderStatus.NEED_VERIFICATION
    # Counters and the sender record itself are untouched.
    assert after["status"] == before["status"] == "120"
    assert after["rounds_completed"] == before["rounds_completed"] == 3
    assert (after["email"], after["original_row"], after["campaign_id"]) == (
        before["email"], before["original_row"], before["campaign_id"])
    assert manager.db.fetch_one("SELECT count(*) FROM senders")[0] == 3
    # The existing status API reports it, once.
    assert manager.get_sender_by_row(target)[2] == SenderStatus.NEED_VERIFICATION
    assert manager.get_need_verification_accounts() == ["target@example.test"]
    # No further sending: it is in no work queue, while untouched siblings still are.
    assert target not in manager.get_available_rows()
    assert target not in manager.get_pending_rows()
    assert target not in manager.get_deferred_retry_rows()
    assert {other, fresh} <= set(manager.get_available_rows())
    # Exactly one restriction event, no duplicate bookkeeping.
    events = manager.db.fetch_all(
        "SELECT action, new_value FROM entity_events WHERE entity_id=? AND action='restricted'", (target,))
    assert [(e["action"], e["new_value"]) for e in events] == [("restricted", "NEED_VERIFICATION")]
    # Failed Checker names the kind and withholds the provider screen.
    classification, record = captured_classification(failed_dir)
    assert classification == f"NEEDS_VERIFICATION/{kind}"
    assert "withheld (provider restriction/verification screen)" in record


def test_later_status_writes_cannot_clear_the_restriction(monkeypatch, manager):
    sender = add_sender(manager, "target@example.test", SenderStatus.PENDING, 2)
    run_failed_login(monkeypatch, manager, sender, fake_login(verification=True, kind="otp"))

    manager.mark_sender_not_logined(sender)
    manager.mark_sender_pending(sender)
    manager.mark_sender_logged_in(sender)
    manager.mark_sender_failed(sender)

    row = sender_row(manager, sender)
    assert row["restriction"] == SenderStatus.NEED_VERIFICATION
    assert manager.get_sender_by_row(sender)[2] == SenderStatus.NEED_VERIFICATION
    assert sender not in manager.get_pending_rows() + manager.get_available_rows()


def test_repeating_the_outcome_does_not_duplicate_records(monkeypatch, manager):
    sender = add_sender(manager, "target@example.test", SenderStatus.PENDING, 2)
    run_failed_login(monkeypatch, manager, sender, fake_login(verification=True, kind="human"))
    run_failed_login(monkeypatch, manager, sender, fake_login(verification=True, kind="human"))

    assert manager.db.fetch_one("SELECT count(*) FROM senders")[0] == 1
    assert manager.db.fetch_one(
        "SELECT count(*) FROM entity_events WHERE entity_id=? AND action='restricted'", (sender,))[0] == 1


def test_an_existing_block_is_not_downgraded_to_verification(monkeypatch, manager):
    sender = add_sender(manager, "target@example.test", SenderStatus.PENDING, 2)
    run_failed_login(monkeypatch, manager, sender, fake_login(blocked=True))
    run_failed_login(monkeypatch, manager, sender, fake_login(verification=True, kind="otp"))

    assert sender_row(manager, sender)["restriction"] == SenderStatus.BLOCKED


def test_only_an_explicit_operator_requeue_clears_verification(monkeypatch, manager):
    sender = add_sender(manager, "target@example.test", SenderStatus.PENDING, 2)
    run_failed_login(monkeypatch, manager, sender, fake_login(verification=True, kind="security_info"))
    assert sender not in manager.get_pending_rows()

    assert manager.requeue_verified_senders() == [sender]

    assert sender_row(manager, sender)["restriction"] is None
    assert sender in manager.get_pending_rows()


def test_a_plain_login_failure_is_still_a_retryable_not_logined(monkeypatch, manager, failed_dir):
    sender = add_sender(manager, "target@example.test", SenderStatus.PENDING, 2)

    run_failed_login(monkeypatch, manager, sender, fake_login())

    row = sender_row(manager, sender)
    assert row["restriction"] is None and row["status"] == SenderStatus.NOT_LOGINED
    assert sender in manager.get_deferred_retry_rows()
    assert captured_classification(failed_dir)[0] == "LOGIN_FAILED"


# ------------------------------------------------ "Almost there" end to end
def test_proof_selection_page_persists_as_need_verification_through_the_real_login(
        monkeypatch, manager, failed_dir):
    """Real Login + real locators.json on a synthetic page -> real handler -> real DB."""
    import lxml.html
    from selenium.webdriver.common.by import By

    from mail_engine.auth.login_checker import Login

    page = lxml.html.fromstring(
        "<html><body><h1>Almost there</h1><span data-testid='subtitle'>"
        "<span>Just one more step to verify it\u2019s you.</span></span>"
        "<span role='button'>Already have a code?</span></body></html>")

    def find(locators, **kwargs):
        return Mock(text="") if any(by == By.XPATH and page.xpath(v) for by, v in locators) else None

    def real_login(driver):
        driver.current_url = "https://login.live.com/ppsecure/post.srf?username=x"
        driver.current_window_handle, driver.window_handles = "main", ["main"]
        login = Login(driver)
        login.utils = Mock()
        login.utils.safe_find_any.side_effect = find
        login.utils.safe_click_any.return_value = False
        login._ensure_on_login_page = Mock(return_value=True)
        for step in ("_enter_email", "_click_next", "_handle_password_selection",
                     "_enter_password", "_submit_password"):
            setattr(login, step, Mock(return_value=True))
        real_login.instance = login
        return login

    target = add_sender(manager, "target@example.test", "120", 2, rounds=3)
    other = add_sender(manager, "other@example.test", SenderStatus.PENDING, 3)
    before = sender_row(manager, target)

    run_failed_login(monkeypatch, manager, target, real_login)

    after = sender_row(manager, target)
    assert after["restriction"] == SenderStatus.NEED_VERIFICATION
    assert (after["status"], after["rounds_completed"]) == (before["status"], before["rounds_completed"]) == ("120", 3)
    assert manager.get_sender_by_row(target)[2] == SenderStatus.NEED_VERIFICATION
    assert target not in manager.get_available_rows() + manager.get_pending_rows() + manager.get_deferred_retry_rows()
    assert other in manager.get_available_rows()
    assert manager.db.fetch_one("SELECT count(*) FROM senders")[0] == 2
    assert len(manager.db.fetch_all(
        "SELECT 1 FROM entity_events WHERE entity_id=? AND action='restricted'", (target,))) == 1
    assert captured_classification(failed_dir)[0] == "NEEDS_VERIFICATION/otp"
    real_login.instance.utils.safe_click_any.assert_not_called()     # verification never completed for the owner
