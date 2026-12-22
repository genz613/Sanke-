"""Sending-limit classification and terminal account handling, without mail."""

from unittest.mock import Mock, call

import pytest

from mail_engine.automation import batch_queue, sender_worker
from mail_engine.automation.campaign_manager import OutlookHandler
from mail_engine.automation.sender_worker import MailSender
from mail_engine.recovery import RecoveryManager
from mail_engine.sender import SenderManager
from mail_engine.config import config


@pytest.mark.parametrize("confirmed", [0, 2])
@pytest.mark.parametrize("recovery", [False, True])
def test_limit_records_messages_and_stops_before_next_batch(monkeypatch, confirmed, recovery):
    monkeypatch.setattr(config, "EMAIL_DELAY_SECONDS", 0)
    monkeypatch.setattr(config, "EMAILS_PER_ACCOUNT_MIN", 5)
    monkeypatch.setattr(config, "EMAILS_PER_ACCOUNT_MAX", 5)
    monkeypatch.setattr(config, "BCC_PER_EMAIL_MIN", 1)
    monkeypatch.setattr(config, "BCC_PER_EMAIL_MAX", 20)
    sender = MailSender.__new__(MailSender)
    sender._recovery_enabled = recovery
    sender._recovery = RecoveryManager() if recovery else None
    sender.recovery_events = []
    sender.current_email = "sender@example.test"
    sender.sender_row = 1
    sender.to_email_id = ""
    sender._is_driver_alive = Mock(return_value=True)
    sender._handle_unexpected_modal = Mock(return_value=False)
    sender.recipient_mgr = Mock()
    sender.recipient_mgr.get_batch_recipients_payload.return_value = ("recipient@example.test", [2])
    sender.content_mgr = Mock()
    sender.sender_excel_mgr = SenderManager.__new__(SenderManager)
    sender.sender_excel_mgr._update_status = Mock()
    sender._compose_and_send = Mock(side_effect=[True] * confirmed + ["LIMIT_REACHED"])

    assert sender.send_process() == (False, confirmed)
    # L() reports recipients, the same unit as the success marker:
    # messages confirmed sent * the day's max BCC size (20 here).
    sender.sender_excel_mgr._update_status.assert_called_once_with(
        1, f"L({confirmed * config.BCC_PER_EMAIL_MAX})")
    assert sender._compose_and_send.call_count == confirmed + 1
    assert sender.recipient_mgr.update_batch_status.call_args_list == (
        [call([2], "USED")] * confirmed + [call([2], None)]
    )


def test_worker_closes_limit_browser_before_delay_and_preserves_status(monkeypatch):
    events = []
    manager = Mock()
    manager.close_browser.side_effect = lambda: events.append("closed")
    monkeypatch.setattr(batch_queue, "BrowserManager", Mock(return_value=manager))
    handler = OutlookHandler.__new__(OutlookHandler)
    handler.driver = manager.launch_browser.return_value
    handler.excel = Mock()
    handler.excel.get_sender_by_row.return_value = ("sender@example.test", "unused", "L(2)", 1)
    handler._perform_email_sending = Mock(return_value=(False, 2))
    login = Mock()
    login.outlook_login.return_value = True
    monkeypatch.setattr("mail_engine.automation.campaign_manager.Login", Mock(return_value=login))
    monkeypatch.setattr(batch_queue, "OutlookHandler", Mock(return_value=handler))
    monkeypatch.setattr(batch_queue.time, "sleep", lambda _: events.append("delay"))
    monkeypatch.setattr("mail_engine.stats.DatabaseManager", Mock())

    batch_queue.MultiBrowserWorker("firefox", [1], 1, is_retry=True).run()

    assert events == ["closed", "delay"]
    manager.close_browser.assert_called_once()
    handler.excel.mark_sender_pending.assert_not_called()
    handler.excel.mark_sender_used.assert_not_called()
    handler.excel.mark_sender_failed.assert_not_called()


def test_late_error_after_editor_disappears_prevents_success(monkeypatch):
    sender = MailSender.__new__(MailSender)
    sender.loc = Mock()
    sender.loc.get_locators.side_effect = lambda key: key
    sender.utils = Mock()
    sender.utils.safe_find_any.side_effect = lambda key, **_: object() if key == "LOGIN_SUCCESS_INDICATORS" else None
    sender._handle_unexpected_modal = Mock()
    sender._inspect_send_failure = Mock(side_effect=[None, "LIMIT_REACHED"])
    clock = [0]
    monkeypatch.setattr(sender_worker.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(sender_worker.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    monkeypatch.setattr(sender_worker, "UI_SEND_SUCCESS_SETTLE", 2)

    assert sender._wait_for_send_result() == "LIMIT_REACHED"
    assert sender._inspect_send_failure.call_count == 2
