"""Regression tests: readiness, native click recovery, and uncertain sends."""

from unittest.mock import Mock

import pytest
from selenium.common.exceptions import ElementClickInterceptedException, StaleElementReferenceException

from mail_engine.auth.login_checker import Login
from mail_engine.auth.login_utils import LoginUtils
from mail_engine.automation import sender_worker
from mail_engine.automation.sender_worker import MailSender
from mail_engine.config import UI_MAILBOX_RECOVERY_ATTEMPTS, config


def element(name, visible=True, enabled=True, **attrs):
    el = Mock(id=name)
    el.is_displayed.return_value = visible
    el.is_enabled.return_value = enabled
    el.get_attribute.side_effect = attrs.get
    return el


def test_lookup_ignores_hidden_first_match():
    driver = Mock()
    hidden, visible = element("hidden", False), element("visible")
    driver.find_elements.return_value = [hidden, visible]
    assert LoginUtils(driver).safe_find_any([("css selector", "input")], 0, True) is visible


def test_click_ignores_disabled_duplicate_and_uses_native_click():
    driver = Mock()
    disabled, visible = element("disabled", **{"aria-disabled": "true"}), element("visible")
    driver.find_elements.return_value = [disabled, visible]
    assert LoginUtils(driver).safe_click_any([("css selector", "button")], 0, True)
    disabled.click.assert_not_called()
    visible.click.assert_called_once()
    driver.execute_script.assert_not_called()


def test_stale_candidate_does_not_hide_live_candidate():
    driver = Mock()
    stale, visible = element("stale"), element("visible")
    stale.is_displayed.side_effect = StaleElementReferenceException()
    driver.find_elements.return_value = [stale, visible]
    assert LoginUtils(driver).safe_find_any([("css selector", "input")], 0, True) is visible


def test_intercepted_click_never_uses_javascript():
    driver = Mock()
    target = element("send")
    target.click.side_effect = ElementClickInterceptedException()
    driver.find_elements.return_value = [target]
    utils = LoginUtils(driver)
    utils.dismiss_known_overlays = Mock(return_value=False)
    assert not utils.safe_click_any([("css selector", "button")], 0, True)
    driver.execute_script.assert_not_called()


def test_loading_screen_consumes_lookup_budget_without_separate_wait():
    driver = Mock()
    driver.find_elements.return_value = [element("loading")]
    utils = LoginUtils(driver)
    utils.wait_for_loading_screen = Mock(side_effect=AssertionError("separate wait"))
    assert utils.safe_find_any([("css selector", "input")], 0) is None


def test_mailbox_url_without_controls_is_not_login_success():
    login = Login(Mock(current_url="https://outlook.live.com/mail/0/"))
    login._check_any_locator = Mock(return_value=False)
    assert not login._login_success()
    login._check_any_locator.return_value = True
    assert login._login_success()
    login.driver.current_url = "https://example.test/?next=outlook.live.com/mail/"
    assert not login._login_success()


def test_yes_does_not_finish_login_before_mailbox(monkeypatch):
    login = Login(Mock())
    login._check_account_blocked = Mock(return_value=False)
    login._is_human_verification = Mock(return_value=False)
    login._login_success = Mock(side_effect=[False, True])
    login._terminal_login_state = Mock(return_value=False)
    login.utils = Mock()
    login._try_login_action = Mock(side_effect=[False, True])  # password absent, Yes clicked
    assert login._handle_post_login("sender@example.test", "unused")
    assert login._login_success.call_count == 2


def test_visible_password_form_does_not_click_back():
    login = Login(Mock())
    login._terminal_login_state = Mock(return_value=False)
    login.utils = Mock()
    login.utils.safe_find_any.return_value = object()
    login._handle_password_selection()
    login.utils.safe_click_any.assert_not_called()
    login.utils.safe_click.assert_not_called()


def test_sign_in_switches_only_to_new_microsoft_tab():
    driver = Mock()
    driver.current_window_handle = "original"
    driver.window_handles = ["original", "ad", "signin"]
    urls = {"original": "https://www.microsoft.com/outlook", "ad": "https://example.test/",
            "signin": "https://login.microsoftonline.com/common/oauth2/v2.0/authorize"}

    def switch(handle):
        driver.current_window_handle = handle
        driver.current_url = urls[handle]

    driver.switch_to.window.side_effect = switch
    switch("original")
    login = Login(driver)
    assert login._switch_to_sign_in_window({"original"})
    assert driver.current_window_handle == "signin"
    driver.close.assert_not_called()
    driver.window_handles = ["original", "ad"]
    switch("original")
    assert not login._switch_to_sign_in_window({"original"})
    assert driver.current_window_handle == "original"


def sender_for_result(editor=True, mailbox=True, error=False, send_button=None):
    # send_button defaults to the editor's presence: while a compose is open its
    # Send button is open too, which is what the older callers assume.
    send_button = editor if send_button is None else send_button
    sender = MailSender.__new__(MailSender)
    sender.loc = Mock()
    sender.loc.get_locators.side_effect = lambda key: key
    sender.utils = Mock()
    values = {"BODY_FIELD": element("editor") if editor else None,
              "SEND_BUTTON": object() if send_button else None,
              "LOGIN_SUCCESS_INDICATORS": object() if mailbox else None,
              "SEND_ERROR": object() if error else None}
    sender.utils.safe_find_any.side_effect = lambda key, **kwargs: values.get(key)
    sender._check_daily_limit = Mock(return_value=False)
    sender._handle_unexpected_modal = Mock(return_value=False)
    return sender


@pytest.mark.parametrize("send_button,mailbox,error,expected", [
    (False, True, False, True),                  # Send gone + mailbox back = sent
    (True, True, False, "SEND_UNCONFIRMED"),     # Send still there = still composing
    (False, False, False, "SEND_UNCONFIRMED"),   # no mailbox to confirm against
    (False, True, True, "SEND_UNCONFIRMED"),     # an error card outranks it
])
def test_send_is_confirmed_by_the_send_button_disappearing(monkeypatch, send_button,
                                                           mailbox, error, expected):
    """The Send button is the signal, not the body/subject/Bcc boxes.

    Outlook can re-render those after a send, which reads as "still composing"
    when the mail has already gone. The Send button belongs to the compose
    window, so it vanishes exactly when the compose closes.
    """
    monkeypatch.setattr(sender_worker, "UI_SEND_CONFIRM_TIMEOUT", 0.01)
    monkeypatch.setattr(sender_worker, "UI_SEND_SUCCESS_SETTLE", 0)
    monkeypatch.setattr(sender_worker, "UI_POLL_INTERVAL", 0)

    sender = sender_for_result(editor=True, mailbox=mailbox, error=error,
                               send_button=send_button)
    assert sender._wait_for_send_result() == expected


def test_a_body_box_that_reappears_does_not_undo_a_confirmed_send(monkeypatch):
    """The Outlook bug this change exists for: boxes come back, Send does not."""
    monkeypatch.setattr(sender_worker, "UI_SEND_CONFIRM_TIMEOUT", 0.05)
    monkeypatch.setattr(sender_worker, "UI_SEND_SUCCESS_SETTLE", 0)
    monkeypatch.setattr(sender_worker, "UI_POLL_INTERVAL", 0)

    # Body and subject are still on screen; only Send has gone.
    sender = sender_for_result(editor=True, mailbox=True, send_button=False)

    assert sender._wait_for_send_result() is True


def test_existing_editor_is_reused():
    sender = sender_for_result(editor=True)
    sender.driver = Mock()

    assert sender._start_new_mail() is True
    sender.utils.safe_click_any.assert_not_called()


def test_the_keyboard_shortcut_is_the_fallback_when_the_button_is_missing():
    sender = sender_for_result(editor=False)
    sender.driver = Mock()
    sender.utils.safe_click_any.return_value = False
    sender._open_compose_via_shortcut = Mock(return_value=True)

    assert sender._start_new_mail() is True
    sender._open_compose_via_shortcut.assert_called_once()


@pytest.mark.parametrize("raised", [False, True])
def test_uncertain_batch_is_held_and_not_retried(monkeypatch, raised):
    monkeypatch.setattr(config, "EMAILS_PER_ACCOUNT_MIN", 2)
    monkeypatch.setattr(config, "EMAILS_PER_ACCOUNT_MAX", 2)
    sender = MailSender.__new__(MailSender)
    sender._recovery_enabled = False
    sender._is_driver_alive = lambda: True
    sender._handle_unexpected_modal = lambda: False
    sender.sender_row = 1
    sender.to_email_id = ""
    sender.recipient_mgr = Mock()
    sender.recipient_mgr.get_batch_recipients_payload.return_value = ("recipient@example.test", [2])
    sender.content_mgr = Mock()

    def send(*args, **kwargs):
        if raised:
            sender._send_attempted = True
            raise RuntimeError("driver disconnected after send")
        return "SEND_UNCONFIRMED"

    sender._compose_and_send = Mock(side_effect=send)
    assert sender.send_process() == (False, 0)
    sender._compose_and_send.assert_called_once()
    sender.recipient_mgr.update_batch_status.assert_called_once_with([2], "SEND_UNCONFIRMED")


@pytest.mark.parametrize("status", ["SEND_UNCONFIRMED", "SEND_UNCONFIRMED|01-01-2000"])
def test_unconfirmed_status_survives_daily_reset_and_reimport(tmp_path, monkeypatch, status):
    import csv

    from mail_engine.recipient import RecipientManager
    from mail_engine.stats import DatabaseManager, SyncManager

    DatabaseManager.reset_instance()
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "review.db"))
    monkeypatch.setattr(config, "ACTIVE_FOLDER", "test-review")
    path = tmp_path / "recipients.csv"
    monkeypatch.setattr(config, "RECIPIENT_EXCEL_PATH", str(path))
    with path.open("w", newline="", encoding="utf-8") as file:
        csv.writer(file).writerows([["Email", "01-01-2000"], ["held@example.test", status]])
    try:
        sync = SyncManager()
        sync._import_recipients()
        row = sync.db.fetch_one("SELECT status FROM recipients")
        assert row["status"] == "SEND_UNCONFIRMED"
        assert RecipientManager().get_batch_recipients(1, 1) == ([], [])
        # Simulate a crash before export: the old CSV has no hold yet.
        with path.open("w", newline="", encoding="utf-8") as file:
            csv.writer(file).writerows([["Email", "Status"], ["held@example.test", ""]])
        sync._import_recipients()
        assert sync.db.fetch_one("SELECT status FROM recipients")["status"] == "SEND_UNCONFIRMED"
    finally:
        DatabaseManager.reset_instance()
