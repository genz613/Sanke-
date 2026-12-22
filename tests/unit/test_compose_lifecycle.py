"""Send lifecycle: reuse an open editor, then clear-and-fill and send.

New mail is opened only when no usable editor exists. Every box is cleared by
its own fill routine immediately before it is typed into::

    existing editor or New mail -> clear+fill fields -> send

These isolated compose tests omit the ledger. Production separately records a
durable DISPATCH_ARMED crash boundary and live native-invocation evidence;
tests/integration/test_batch_boundary_review.py pins that distinction. A false
helper return alone does not prove that no native Send command was invoked.
"""

from unittest.mock import Mock, call

import pytest

from mail_engine.automation import sender_worker
from mail_engine.automation.sender_worker import MailSender
from mail_engine.config import config

OLD_BCC = "old1@example.test;old2@example.test"
NEW_BCC = "new1@example.test;new2@example.test"


def field(value=""):
    """A compose box that remembers what was typed into it."""
    element = Mock()
    state = {"value": value}

    def send_keys(*args):
        from selenium.webdriver.common.keys import Keys
        if args == (Keys.CONTROL, "a"):
            state["selected"] = True
        elif args in [(Keys.DELETE,), (Keys.BACK_SPACE,)]:
            if state.pop("selected", False):
                state["value"] = ""
        elif args not in [(Keys.TAB,), (Keys.ENTER,)]:
            state["value"] += "".join(str(a) for a in args)
            state.pop("selected", None)

    element.send_keys.side_effect = send_keys
    element.get_attribute.side_effect = (
        lambda attr: state["value"] if attr in {"value", "textContent"} else None
    )
    element.current = lambda: state["value"]
    return element


def _replace(element, text):
    """What _clipboard_copy_and_paste does: clear, then type."""
    from mail_engine.utils.selenium_input import clear_input
    clear_input(element)
    element.send_keys(text)
    return True


def sender(bcc="", subject="", body="", *, editor=True):
    """A MailSender whose mailbox can open a compose window."""
    s = MailSender.__new__(MailSender)
    s.driver = Mock()
    s.loc = Mock()
    s.loc.get_locators.side_effect = lambda key: key
    s.utils = Mock()

    fields = {
        "TO_FIELD": field(), "BCC_FIELD": field(bcc),
        "SUBJECT_FIELD": field(subject), "BODY_FIELD": field(body),
    }
    s.fields = fields
    s.editor_open = editor
    s.clicks = []

    def click(key, **kwargs):
        s.clicks.append(key)
        if key == "NEW_MAIL":
            s.editor_open = True
        return True

    s.utils.safe_find_any.side_effect = lambda key, **kw: (
        fields.get(key) if key != "BODY_FIELD" or s.editor_open else None
    )
    s.utils.safe_click_any.side_effect = click
    s._retry_find = Mock(side_effect=lambda key, **kw: fields.get(key))

    s.sender_excel_mgr = Mock()
    s.sender_row = 1
    s.current_email = "s@example.test"
    s.recipient_mgr = Mock()
    s.content_mgr = Mock()
    s.to_email_id = ""
    s._recovery_enabled = False
    s._mailbox_recoveries = 0
    s._is_driver_alive = Mock(return_value=True)
    s._safe_action = Mock()
    s._handle_unexpected_modal = Mock(return_value=False)
    s._handle_inline_images_modal = Mock(return_value=False)
    s._handle_attachment_reminder = Mock(return_value=False)
    s._handle_missing_subject = Mock(return_value=False)
    s._check_daily_limit = Mock(return_value=False)
    s._clipboard_copy_and_paste = Mock(side_effect=lambda text, el, **kw: _replace(el, text))
    s._wait_for_send_result = Mock(return_value=True)
    return s


# ------------------------------------------------------- reuse or open editor
def test_an_open_editor_is_reused_without_new_mail():
    s = sender()

    assert s._start_new_mail() is True
    assert s.clicks == []


def test_a_populated_editor_is_reused():
    s = sender(bcc=OLD_BCC, subject="Old subject", body="Old body")

    assert s._start_new_mail() is True
    assert s.clicks == []


def test_new_mail_opens_only_when_no_editor_exists():
    s = sender(editor=False)

    assert s._start_new_mail() is True
    assert s.clicks == ["NEW_MAIL"]


@pytest.mark.parametrize("menu_open", [False, True])
def test_new_ribbon_menu_opens_mail_without_using_shortcut(menu_open):
    s = sender(editor=False)
    s._open_compose_via_shortcut = Mock()

    def find(key, **kwargs):
        if key == "NEW_MAIL_MENU" or (key == "NEW_MAIL_MENU_ITEM" and menu_open):
            return Mock()
        return s.fields["BODY_FIELD"] if key == "BODY_FIELD" and s.editor_open else None

    def click(key, **kwargs):
        s.clicks.append(key)
        if key == "NEW_MAIL_MENU":
            return True
        if key == "NEW_MAIL_MENU_ITEM":
            s.editor_open = True
            return True
        return False

    s.utils.safe_find_any.side_effect = find
    s.utils.safe_click_any.side_effect = click

    assert s._start_new_mail() is True

    expected = ["NEW_MAIL", "NEW_MAIL_MENU_ITEM"] if menu_open else ["NEW_MAIL", "NEW_MAIL_MENU", "NEW_MAIL_MENU_ITEM"]
    assert s.clicks == expected
    s._open_compose_via_shortcut.assert_not_called()


def test_a_disabled_editor_is_not_reused():
    s = sender()
    s.fields["BODY_FIELD"].is_enabled.return_value = False

    assert s._start_new_mail() is False
    assert s.clicks == ["NEW_MAIL"]


def test_a_late_editor_does_not_trigger_the_shortcut():
    s = sender(editor=False)
    s.utils.safe_click_any.side_effect = lambda key, **kw: setattr(s, "editor_open", True) or False
    s._open_compose_via_shortcut = Mock()

    assert s._start_new_mail() is True
    s._open_compose_via_shortcut.assert_not_called()


def test_the_shortcut_is_the_fallback_when_the_button_is_missing():
    s = sender(editor=False)
    s.utils.safe_click_any.side_effect = lambda key, **kw: False
    s._open_compose_via_shortcut = Mock(return_value=True)

    assert s._start_new_mail() is True
    s._open_compose_via_shortcut.assert_called_once()


def test_old_compose_recovery_helpers_do_not_return():
    for gone in ("_open_compose", "_compose_is_reusable",
                 "_field_has_content", "_clear_compose_fields"):
        assert not hasattr(MailSender, gone), f"{gone} must not come back"


# ------------------------------------------------------ clear then fill each
def test_each_box_is_cleared_then_filled():
    s = sender(bcc=OLD_BCC, subject="Old subject", body="Old body")

    assert s._compose_and_send("", NEW_BCC, "New subject", "New body") is True

    assert s.fields["BCC_FIELD"].current() == NEW_BCC
    assert s.fields["SUBJECT_FIELD"].current() == "New subject"
    assert s.fields["BODY_FIELD"].current() == "New body"
    assert "NEW_MAIL" not in s.clicks
    assert s.clicks.count("SEND_BUTTON") == 1


def test_a_fresh_window_is_filled_and_sent():
    s = sender(editor=False)

    assert s._compose_and_send("", NEW_BCC, "New subject", "New body") is True

    assert s.clicks.count("NEW_MAIL") == 1
    assert s.fields["BCC_FIELD"].current() == NEW_BCC
    assert s.clicks.count("SEND_BUTTON") == 1


def test_a_reused_to_field_must_clear_before_send(monkeypatch):
    monkeypatch.setattr(config, "TO_FIELD", False)
    s = sender(bcc=OLD_BCC, subject="Old subject", body="Old body")
    s.fields["TO_FIELD"] = field("previous@example.test")
    s._retry_find = Mock(side_effect=lambda key, **kw: s.fields.get(key))

    assert s._compose_and_send("", NEW_BCC, "New subject", "New body") is True
    assert s.fields["TO_FIELD"].current() == ""


def test_a_failed_to_clear_stops_before_send(monkeypatch):
    monkeypatch.setattr(config, "TO_FIELD", False)
    s = sender()
    s.fields["TO_FIELD"].send_keys.side_effect = RuntimeError("input detached")

    assert s._compose_and_send("", NEW_BCC, "New subject", "New body") is False
    assert "SEND_BUTTON" not in s.clicks


def test_a_silent_to_clear_failure_stops_before_send(monkeypatch):
    monkeypatch.setattr(config, "TO_FIELD", False)
    s = sender()
    s.fields["TO_FIELD"] = field("previous@example.test")
    s.fields["TO_FIELD"].send_keys.side_effect = lambda *keys: None
    s._retry_find = Mock(side_effect=lambda key, **kw: s.fields.get(key))

    assert s._compose_and_send("", NEW_BCC, "New subject", "New body") is False
    assert "SEND_BUTTON" not in s.clicks


def test_a_missing_to_field_stops_before_send(monkeypatch):
    monkeypatch.setattr(config, "TO_FIELD", False)
    s = sender()
    s._retry_find = Mock(side_effect=lambda key, **kw: (
        None if key == "TO_FIELD" else s.fields.get(key)
    ))

    assert s._compose_and_send("", NEW_BCC, "New subject", "New body") is False
    assert "SEND_BUTTON" not in s.clicks


def test_bcc_paste_stops_if_the_old_value_survives_clear(monkeypatch):
    monkeypatch.setattr(sender_worker.pyperclip, "copy", lambda text: None)
    s = sender()
    bcc = field(OLD_BCC)
    bcc.send_keys.side_effect = lambda *keys: None

    assert MailSender._clipboard_copy_and_paste(s, NEW_BCC, bcc) is False
    assert bcc.current() == OLD_BCC


# ------------------------------------------------------ failure before send
def test_a_field_failure_stops_before_send():
    s = sender()
    s._retry_find = Mock(side_effect=lambda key, **kw: None if key == "BODY_FIELD" else s.fields.get(key))

    assert s._compose_and_send("", NEW_BCC, "New subject", "New body") is False
    assert "SEND_BUTTON" not in s.clicks
    assert s._send_attempted is False


def test_a_missing_send_button_is_a_before_send_failure():
    """Nothing was submitted, so the batch is retryable, not quarantined."""
    s = sender()
    s.utils.safe_click_any.side_effect = (
        lambda key, **kw: False if key == "SEND_BUTTON" else s.clicks.append(key) or True
    )

    assert s._compose_and_send("", NEW_BCC, "New subject", "New body") is False
    assert s._send_attempted is False


def test_a_before_send_failure_releases_the_batch(monkeypatch):
    monkeypatch.setattr(config, "EMAILS_PER_ACCOUNT_MIN", 1)
    monkeypatch.setattr(config, "EMAILS_PER_ACCOUNT_MAX", 1)
    monkeypatch.setattr(config, "EMAIL_DELAY_SECONDS", 0)
    monkeypatch.setattr(sender_worker.time, "sleep", lambda _: None)
    s = sender()
    s.recipient_mgr.get_batch_recipients_payload.return_value = ("bcc@example.test", [9])
    s._compose_and_send = Mock(return_value=False)

    s.send_process()

    s.recipient_mgr.update_batch_status.assert_called_with([9], None)


# ----------------------------------------------------------- the happy loop
def test_each_batch_is_committed_once_and_the_next_is_requested(monkeypatch):
    monkeypatch.setattr(config, "EMAILS_PER_ACCOUNT_MIN", 3)
    monkeypatch.setattr(config, "EMAILS_PER_ACCOUNT_MAX", 3)
    monkeypatch.setattr(config, "EMAIL_DELAY_SECONDS", 0)
    monkeypatch.setattr(sender_worker.time, "sleep", lambda _: None)
    s = sender()
    s.recipient_mgr.get_batch_recipients_payload.side_effect = [
        ("a@example.test", [1]), ("b@example.test", [2]), ("c@example.test", [3]),
    ]
    s._compose_and_send = Mock(return_value=True)

    ok, sent = s.send_process()

    assert (ok, sent) == (True, 3)
    assert s.recipient_mgr.update_batch_status.call_args_list == [
        call([1], "USED"), call([2], "USED"), call([3], "USED"),
    ]


# ---------------------------------------------------- unknown after the send
def test_an_undeterminable_outcome_is_held_and_never_resent(monkeypatch):
    """The held batch is quarantined; the account reloads and takes a NEW one.

    Outlook may well have delivered it, so re-offering those recipients would
    duplicate the mail. A stuck page must not cost the account its whole quota
    either, so the session reloads and continues with the next batch.
    """
    monkeypatch.setattr(config, "EMAILS_PER_ACCOUNT_MIN", 4)
    monkeypatch.setattr(config, "EMAILS_PER_ACCOUNT_MAX", 4)
    monkeypatch.setattr(config, "EMAIL_DELAY_SECONDS", 0)
    monkeypatch.setattr(sender_worker.time, "sleep", lambda _: None)
    s = sender()
    s.recipient_mgr.get_batch_recipients_payload.side_effect = [
        ("a@example.test", [4]), ("b@example.test", [5]),
        ("c@example.test", [6]), ("d@example.test", [7]),
    ]
    s._recover_mailbox = Mock(return_value=True)
    s._compose_and_send = Mock(side_effect=["SEND_UNCONFIRMED", True, True, True])

    ok, sent = s.send_process()

    assert (ok, sent) == (True, 3)
    held = [c for c in s.recipient_mgr.update_batch_status.call_args_list
            if c.args[1] == "SEND_UNCONFIRMED"]
    assert held == [call([4], "SEND_UNCONFIRMED")]        # held exactly once
    # Batch [4] is never handed out again; the later ones are fresh.
    assert [c.args[0] for c in s.recipient_mgr.update_batch_status.call_args_list]         == [[4], [5], [6], [7]]


def test_repeated_unconfirmed_sends_stop_the_session(monkeypatch):
    """Bounded by the reload budget, so a broken mailbox cannot spin."""
    monkeypatch.setattr(config, "EMAILS_PER_ACCOUNT_MIN", 9)
    monkeypatch.setattr(config, "EMAILS_PER_ACCOUNT_MAX", 9)
    monkeypatch.setattr(config, "EMAIL_DELAY_SECONDS", 0)
    monkeypatch.setattr(sender_worker.time, "sleep", lambda _: None)
    s = sender()
    s.recipient_mgr.get_batch_recipients_payload.side_effect = [
        (f"{n}@example.test", [n]) for n in range(1, 10)
    ]
    s._recover_mailbox = Mock(side_effect=[True, False])   # budget runs out
    s._compose_and_send = Mock(return_value="SEND_UNCONFIRMED")

    ok, sent = s.send_process()

    assert (ok, sent) == (False, 0)
    assert s._compose_and_send.call_count == 2            # stopped, not looping


def test_an_exception_after_the_send_click_is_uncertain(monkeypatch):
    monkeypatch.setattr(config, "EMAILS_PER_ACCOUNT_MIN", 1)
    monkeypatch.setattr(config, "EMAILS_PER_ACCOUNT_MAX", 1)
    monkeypatch.setattr(config, "EMAIL_DELAY_SECONDS", 0)
    monkeypatch.setattr(sender_worker.time, "sleep", lambda _: None)
    s = sender()
    s.recipient_mgr.get_batch_recipients_payload.return_value = ("bcc@example.test", [4])

    def blow_up(*_a, **_kw):
        s._send_attempted = True            # the click had already landed
        raise RuntimeError("browser died mid-send")

    s._compose_and_send = Mock(side_effect=blow_up)

    s.send_process()

    s.recipient_mgr.update_batch_status.assert_called_once_with([4], "SEND_UNCONFIRMED")


def test_an_exception_before_the_send_click_releases_the_batch(monkeypatch):
    monkeypatch.setattr(config, "EMAILS_PER_ACCOUNT_MIN", 1)
    monkeypatch.setattr(config, "EMAILS_PER_ACCOUNT_MAX", 1)
    monkeypatch.setattr(config, "EMAIL_DELAY_SECONDS", 0)
    monkeypatch.setattr(sender_worker.time, "sleep", lambda _: None)
    s = sender()
    s.recipient_mgr.get_batch_recipients_payload.return_value = ("bcc@example.test", [4])
    s._compose_and_send = Mock(side_effect=RuntimeError("died before send"))

    s.send_process()

    s.recipient_mgr.update_batch_status.assert_called_with([4], None)


# -------------------------------------------------------------- daily limit
@pytest.mark.parametrize("sent_before_limit", [0, 2])
def test_the_limit_closes_the_sender_and_marks_the_row(monkeypatch, sent_before_limit):
    """Unchanged: L(<mails sent> * bcc max), session stops, batch released."""
    monkeypatch.setattr(config, "EMAILS_PER_ACCOUNT_MIN", 9)
    monkeypatch.setattr(config, "EMAILS_PER_ACCOUNT_MAX", 9)
    monkeypatch.setattr(config, "EMAIL_DELAY_SECONDS", 0)
    monkeypatch.setattr(sender_worker.time, "sleep", lambda _: None)
    s = sender()
    s.recipient_mgr.get_batch_recipients_payload.return_value = ("bcc@example.test", [5])
    s._compose_and_send = Mock(side_effect=[True] * sent_before_limit + ["LIMIT_REACHED"])

    ok, sent = s.send_process()

    assert (ok, sent) == (False, sent_before_limit)
    s.sender_excel_mgr.mark_sender_limit_reached.assert_called_once_with(1, sent_before_limit)
    assert s._compose_and_send.call_count == sent_before_limit + 1


def test_the_limit_notice_stops_the_message_before_new_mail_is_clicked():
    s = sender()
    s._check_daily_limit = Mock(return_value=True)
    s._start_new_mail = Mock()

    assert s._compose_and_send("", NEW_BCC, "Subj", "Body") == "LIMIT_REACHED"
    s._start_new_mail.assert_not_called()


# ------------------------------------------------- send confirmation timing
def waiter(**overrides):
    """A sender with the REAL _wait_for_send_result bound back on."""
    s = sender()
    s._wait_for_send_result = MailSender._wait_for_send_result.__get__(s)
    s._inspect_send_failure = Mock(return_value=None)
    for key, value in overrides.items():
        setattr(s, key, value)
    return s


def test_the_settle_wait_happens_before_the_first_check(monkeypatch):
    """Wait 2s after Send, then look — not the other way round."""
    order = []
    monkeypatch.setattr(sender_worker, "UI_SEND_SUCCESS_SETTLE", 2)
    monkeypatch.setattr(sender_worker, "UI_SEND_CONFIRM_TIMEOUT", 5)
    monkeypatch.setattr(sender_worker, "UI_POLL_INTERVAL", 0)
    monkeypatch.setattr(sender_worker.time, "sleep", lambda s: order.append(f"slept {s}"))

    s = waiter()
    s.utils.safe_find_any.side_effect = lambda key, **kw: (
        None if key in ("SEND_BUTTON", "SEND_CONFIRMATION")
        else order.append("checked") or object()
    )

    assert s._wait_for_send_result() is True
    assert order[0] == "slept 2"          # the wait comes first


def test_a_gone_send_button_confirms_without_a_second_wait(monkeypatch):
    monkeypatch.setattr(sender_worker, "UI_SEND_SUCCESS_SETTLE", 0)
    monkeypatch.setattr(sender_worker, "UI_SEND_CONFIRM_TIMEOUT", 5)
    monkeypatch.setattr(sender_worker, "UI_POLL_INTERVAL", 0)
    sleeps = []
    monkeypatch.setattr(sender_worker.time, "sleep", lambda s: sleeps.append(s))

    s = waiter()
    s.utils.safe_find_any.side_effect = lambda key, **kw: (
        None if key in ("SEND_BUTTON", "SEND_CONFIRMATION") else object()
    )

    assert s._wait_for_send_result() is True
    assert sleeps == [0]                  # only the settle, no polling loop


def test_a_still_visible_send_button_keeps_waiting(monkeypatch):
    monkeypatch.setattr(sender_worker, "UI_SEND_SUCCESS_SETTLE", 0)
    monkeypatch.setattr(sender_worker, "UI_SEND_CONFIRM_TIMEOUT", 0.05)
    monkeypatch.setattr(sender_worker, "UI_POLL_INTERVAL", 0.01)

    s = waiter()
    s.utils.safe_find_any.side_effect = lambda key, **kw: (
        None if key == "SEND_CONFIRMATION" else object()      # Send still there
    )

    assert s._wait_for_send_result() == "SEND_UNCONFIRMED"


def test_an_error_card_raised_after_the_compose_closes_is_not_a_success(monkeypatch):
    """Outlook can close the compose and only then report a rejection."""
    monkeypatch.setattr(sender_worker, "UI_SEND_SUCCESS_SETTLE", 0)
    monkeypatch.setattr(sender_worker, "UI_SEND_CONFIRM_TIMEOUT", 5)
    monkeypatch.setattr(sender_worker, "UI_POLL_INTERVAL", 0)
    monkeypatch.setattr(sender_worker.time, "sleep", lambda _: None)

    # Clean on the first look, rejected on the second.
    s = waiter(_inspect_send_failure=Mock(side_effect=[None, "LIMIT_REACHED"]))
    s.utils.safe_find_any.side_effect = lambda key, **kw: (
        None if key in ("SEND_BUTTON", "SEND_CONFIRMATION") else object()
    )

    assert s._wait_for_send_result() == "LIMIT_REACHED"


def test_an_unconfirmed_send_reloads_then_starts_a_new_mail(monkeypatch):
    """The full chain, with the real _recover_mailbox and _start_new_mail.

        hold batch -> Ctrl+Shift+R -> mailbox back -> New mail -> next batch
    """
    monkeypatch.setattr(config, "EMAILS_PER_ACCOUNT_MIN", 2)
    monkeypatch.setattr(config, "EMAILS_PER_ACCOUNT_MAX", 2)
    monkeypatch.setattr(config, "EMAIL_DELAY_SECONDS", 0)
    monkeypatch.setattr(sender_worker.time, "sleep", lambda _: None)

    s = sender()
    steps = []
    s.recipient_mgr.get_batch_recipients_payload.side_effect = [
        ("a@example.test", [1]), ("b@example.test", [2]),
    ]

    body = Mock()
    def reload_mailbox(*keys):
        steps.append("ctrl+shift+R")
        s.editor_open = False
    body.send_keys.side_effect = reload_mailbox
    s.driver.find_element.return_value = body

    def click(key, **kwargs):
        steps.append(key)
        if key == "NEW_MAIL":
            s.editor_open = True
        return True

    s.utils.safe_click_any.side_effect = click
    s.utils.safe_find_any.side_effect = lambda key, **kw: (
        Mock() if key == "NEW_MAIL" else
        s.fields.get(key) if key != "BODY_FIELD" or s.editor_open else None
    )

    # First message cannot be confirmed; the second goes out fine.
    outcomes = iter(["SEND_UNCONFIRMED", True])
    s._wait_for_send_result = Mock(side_effect=lambda: next(outcomes))

    ok, sent = s.send_process()

    assert (ok, sent) == (True, 1)
    # Reload happened, and the very next browser action was New mail.
    assert "ctrl+shift+R" in steps
    after_reload = steps[steps.index("ctrl+shift+R") + 1:]
    assert after_reload[0] == "NEW_MAIL"
    # The unconfirmed batch is held and never re-offered.
    s.recipient_mgr.update_batch_status.assert_any_call([1], "SEND_UNCONFIRMED")
    assert [c.args[0] for c in s.recipient_mgr.update_batch_status.call_args_list] == [[1], [2]]


def test_the_shortcut_covers_a_missing_new_mail_button_after_a_reload():
    """If the button is gone after reloading, the "n" shortcut still starts one."""
    s = sender(editor=False)
    s.utils.safe_click_any.side_effect = lambda key, **kw: False
    s._open_compose_via_shortcut = Mock(return_value=True)

    assert s._start_new_mail() is True
    s._open_compose_via_shortcut.assert_called_once()
