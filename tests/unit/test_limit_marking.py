"""The sending-limit notice must always end as L(<mails sent>) on the sender row."""

from unittest.mock import Mock

import pytest

from mail_engine.automation import sender_worker
from mail_engine.automation.sender_worker import MailSender
from mail_engine.config import config


def sender(**overrides):
    s = MailSender.__new__(MailSender)
    s.driver = Mock()
    s.loc = Mock()
    s.loc.get_locators.side_effect = lambda key: key
    s.utils = Mock()
    s.utils.safe_find_any.return_value = None
    s.sender_excel_mgr = Mock()
    s.sender_row = 7
    s.current_email = "s@example.test"
    s.recipient_mgr = Mock()
    s.content_mgr = Mock()
    s.to_email_id = ""
    s._recovery_enabled = False
    s._is_driver_alive = Mock(return_value=True)
    s._safe_action = Mock()
    s._handle_unexpected_modal = Mock(return_value=False)
    s._mailbox_recoveries = 0
    for key, value in overrides.items():
        setattr(s, key, value)
    return s


# ------------------------------------------------- the proactive check runs
def test_the_limit_notice_is_caught_before_composing_another_message():
    """Regression: check_limit was passed in and never read, so this never ran."""
    s = sender()
    s._check_daily_limit = Mock(return_value=True)
    s._start_new_mail = Mock()

    result = s._compose_and_send("to@example.test", "bcc@example.test", "Subj", "Body",
                                 check_limit=True)

    assert result == "LIMIT_REACHED"
    s._start_new_mail.assert_not_called()    # no wasted compose cycle


def test_the_cadence_flag_skips_the_upfront_probe():
    """check_limit=False skips the probe before composing, per the cadence.

    The probe on the *failure* path is separate and always runs — see
    test_a_mailbox_that_will_not_open_a_message_is_checked_for_the_limit.
    """
    s = sender()
    s._check_daily_limit = Mock(return_value=True)
    s._start_new_mail = Mock(return_value=True)      # opens fine, no failure path
    s._retry_find = Mock(return_value=None)          # stop right after opening

    s._compose_and_send("to@example.test", "bcc@example.test", "Subj", "Body",
                        check_limit=False)

    s._check_daily_limit.assert_not_called()


def test_a_mailbox_that_will_not_open_a_message_is_checked_for_the_limit():
    """A mailbox at its limit refuses new messages; that is not a page fault.

    Without this the account burns three strikes and two reloads before being
    abandoned, and its row never gets L(...).
    """
    s = sender()
    s._check_daily_limit = Mock(return_value=True)
    s._start_new_mail = Mock(return_value=False)

    result = s._compose_and_send("to@example.test", "bcc@example.test", "Subj", "Body",
                                 check_limit=False)

    assert result == "LIMIT_REACHED"


def test_a_genuine_page_fault_is_still_reported_as_unavailable(capsys):
    s = sender()
    s._check_daily_limit = Mock(return_value=False)
    s._start_new_mail = Mock(return_value=False)
    s.utils.safe_find_any.return_value = None

    result = s._compose_and_send("to@example.test", "bcc@example.test", "Subj", "Body")

    assert result == "COMPOSE_UNAVAILABLE"
    out = capsys.readouterr().out
    assert "Could not open a new mail window" in out
    assert "page=" in out and "visible=" in out        # diagnostics printed


# --------------------------------------------------- the row is marked L(n)
@pytest.mark.parametrize("sent_before_limit", [0, 1, 12])
def test_the_row_is_marked_with_the_number_of_mails_sent(monkeypatch, sent_before_limit):
    monkeypatch.setattr(config, "EMAILS_PER_ACCOUNT_MIN", 30)
    monkeypatch.setattr(config, "EMAILS_PER_ACCOUNT_MAX", 30)
    monkeypatch.setattr(config, "EMAIL_DELAY_SECONDS", 0)
    monkeypatch.setattr(sender_worker.time, "sleep", lambda _: None)

    s = sender()
    s.recipient_mgr.get_batch_recipients_payload.return_value = ("bcc@example.test", [5])
    # N good sends, then Outlook reports the limit.
    s._compose_and_send = Mock(side_effect=[True] * sent_before_limit + ["LIMIT_REACHED"])

    ok, sent = s.send_process()

    assert (ok, sent) == (False, sent_before_limit)
    s.sender_excel_mgr.mark_sender_limit_reached.assert_called_once_with(7, sent_before_limit)


def test_the_rejected_batch_is_released_not_counted():
    """The message that hit the limit never went out, so its people go back."""
    s = sender()
    s.recipient_mgr.get_batch_recipients_payload.return_value = ("bcc@example.test", [5])
    s._compose_and_send = Mock(return_value="LIMIT_REACHED")

    s.send_process()

    s.recipient_mgr.update_batch_status.assert_called_once_with([5], None)


def test_the_sender_session_stops_at_the_limit():
    """No point composing again once the mailbox is done for the day."""
    s = sender()
    s.recipient_mgr.get_batch_recipients_payload.return_value = ("bcc@example.test", [5])
    s._compose_and_send = Mock(return_value="LIMIT_REACHED")

    s.send_process()

    assert s._compose_and_send.call_count == 1


def test_the_marker_reports_recipients_not_messages(monkeypatch):
    """L() uses the same unit as the success marker: recipients."""
    from mail_engine.sender.sender_manager import SenderManager

    monkeypatch.setattr(config, "BCC_PER_EMAIL_MAX", 22)
    manager = SenderManager.__new__(SenderManager)
    manager._update_status = Mock()

    manager.mark_sender_limit_reached(7, 12)

    manager._update_status.assert_called_once_with(7, "L(264)")    # 12 * 22


def test_both_completion_markers_share_one_unit(monkeypatch):
    """A row reading 792 and one reading L(264) must mean the same thing."""
    from mail_engine.sender.sender_manager import SenderManager

    monkeypatch.setattr(config, "BCC_PER_EMAIL_MAX", 22)
    manager = SenderManager.__new__(SenderManager)
    manager._update_status = Mock()

    manager.mark_sender_used(7, 36)
    manager.mark_sender_limit_reached(7, 36)

    written = [call.args[1] for call in manager._update_status.call_args_list]
    assert written == ["792", "L(792)"]        # identical count, one capped


def test_a_limit_on_the_first_message_still_marks_the_row():
    from mail_engine.sender.sender_manager import SenderManager

    manager = SenderManager.__new__(SenderManager)
    manager._update_status = Mock()

    manager.mark_sender_limit_reached(7, 0)

    manager._update_status.assert_called_once_with(7, "L(0)")
