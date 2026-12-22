"""A missing compose surface reloads the mailbox instead of killing the account.

Before this, three compose failures aborted the sender session and closed the
browser — even though the account was fine and only the page was hung.
"""

from unittest.mock import Mock

import pytest

from mail_engine.automation import sender_worker
from mail_engine.automation.sender_worker import MailSender
from mail_engine.config import UI_MAILBOX_RECOVERY_ATTEMPTS, config


def sender(**overrides):
    s = MailSender.__new__(MailSender)
    s.driver = Mock()
    s.loc = Mock()
    s.loc.get_locators.side_effect = lambda key: key
    s.utils = Mock()
    s._handle_unexpected_modal = Mock(return_value=False)
    s._mailbox_recoveries = 0
    s.recipient_mgr = Mock()
    s.content_mgr = Mock()
    s.sender_row = 1
    s.to_email_id = ""
    s._recovery_enabled = False
    s._is_driver_alive = Mock(return_value=True)
    s._safe_action = Mock()
    for key, value in overrides.items():
        setattr(s, key, value)
    return s


# ------------------------------------------------------------ hard refresh
def test_hard_refresh_sends_control_shift_r():
    s = sender()
    body = Mock()
    s.driver.find_element.return_value = body

    assert s._hard_refresh() is True
    keys = body.send_keys.call_args.args
    assert "r" in keys and len(keys) == 3          # Ctrl + Shift + r


def test_hard_refresh_falls_back_to_a_normal_reload():
    s = sender()
    s.driver.find_element.side_effect = RuntimeError("no body")

    assert s._hard_refresh() is True
    s.driver.refresh.assert_called_once()


def test_hard_refresh_reports_failure_rather_than_raising():
    s = sender()
    s.driver.find_element.side_effect = RuntimeError("gone")
    s.driver.refresh.side_effect = RuntimeError("gone")

    assert s._hard_refresh() is False


# --------------------------------------------------------- mailbox readiness
@pytest.mark.parametrize("present,ready", [
    ("NEW_MAIL", True),
    ("LOGIN_SUCCESS_INDICATORS", True),
    ("BODY_FIELD", True),
    ("NOTHING", False),
])
def test_mailbox_readiness_needs_positive_evidence(present, ready):
    s = sender()
    s.utils.safe_find_any.side_effect = lambda key, **kw: object() if key == present else None

    assert s._mailbox_is_ready(timeout=0) is ready


# -------------------------------------------------------------- the budget
def test_recovery_is_bounded_per_sender_session():
    s = sender()
    s.utils.safe_find_any.return_value = object()      # mailbox always comes back

    for n in range(UI_MAILBOX_RECOVERY_ATTEMPTS):
        assert s._recover_mailbox() is True
        assert s._mailbox_recoveries == n + 1

    assert s._recover_mailbox() is False               # budget spent
    assert s._mailbox_recoveries == UI_MAILBOX_RECOVERY_ATTEMPTS


def test_a_mailbox_that_does_not_come_back_is_reported():
    s = sender()
    s.utils.safe_find_any.return_value = None

    assert s._recover_mailbox("test") is False


# ------------------------------------------------------- the strike is saved
def test_a_missing_compose_reloads_instead_of_spending_a_strike(monkeypatch, capsys):
    """The regression: compose trouble must not abort a healthy account."""
    monkeypatch.setattr(config, "EMAILS_PER_ACCOUNT_MIN", 4)
    monkeypatch.setattr(config, "EMAILS_PER_ACCOUNT_MAX", 4)
    monkeypatch.setattr(config, "EMAIL_DELAY_SECONDS", 0)
    monkeypatch.setattr(sender_worker.time, "sleep", lambda _: None)

    s = sender()
    s.recipient_mgr.get_batch_recipients_payload.return_value = ("bcc@example.test", [7])
    s._recover_mailbox = Mock(return_value=True)
    # Compose is unavailable twice, then sending works.
    s._compose_and_send = Mock(side_effect=["COMPOSE_UNAVAILABLE", "COMPOSE_UNAVAILABLE",
                                            True, True])

    ok, sent = s.send_process()

    assert (ok, sent) == (True, 2)                 # the two good rounds sent
    assert s._recover_mailbox.call_count == 2
    output = capsys.readouterr().out
    assert "Send attempt failed" not in output     # no strike was counted


def test_compose_trouble_still_fails_once_recovery_is_exhausted(monkeypatch, capsys):
    monkeypatch.setattr(config, "EMAILS_PER_ACCOUNT_MIN", 3)
    monkeypatch.setattr(config, "EMAILS_PER_ACCOUNT_MAX", 3)
    monkeypatch.setattr(config, "EMAIL_DELAY_SECONDS", 0)
    monkeypatch.setattr(sender_worker.time, "sleep", lambda _: None)

    s = sender()
    s.recipient_mgr.get_batch_recipients_payload.return_value = ("bcc@example.test", [7])
    s._recover_mailbox = Mock(return_value=False)      # mailbox never returns
    s._compose_and_send = Mock(return_value="COMPOSE_UNAVAILABLE")

    ok, sent = s.send_process()

    assert (ok, sent) == (False, 0)
    assert "Three failures in a row" in capsys.readouterr().out


def test_the_batch_is_released_when_compose_is_unavailable(monkeypatch):
    """Recipients must go back to the pool, never be burned by a page problem."""
    monkeypatch.setattr(config, "EMAILS_PER_ACCOUNT_MIN", 2)
    monkeypatch.setattr(config, "EMAILS_PER_ACCOUNT_MAX", 2)
    monkeypatch.setattr(config, "EMAIL_DELAY_SECONDS", 0)
    monkeypatch.setattr(sender_worker.time, "sleep", lambda _: None)

    s = sender()
    s.recipient_mgr.get_batch_recipients_payload.return_value = ("bcc@example.test", [7])
    s._recover_mailbox = Mock(return_value=True)
    s._compose_and_send = Mock(side_effect=["COMPOSE_UNAVAILABLE", True])

    s.send_process()

    s.recipient_mgr.update_batch_status.assert_any_call([7], None)
