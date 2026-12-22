"""The mailing path types subject/body/To and pastes only Bcc."""

from unittest.mock import Mock, call

import pytest
from selenium.webdriver.common.keys import Keys

from mail_engine.automation import sender_worker
from mail_engine.automation.sender_worker import MailSender
from mail_engine.templates import RenderedBody


def input_field():
    """A field that models select-all and delete as two separate gestures.

    CONTROL is released before DELETE, so the clear arrives as Ctrl+A followed
    by a plain DELETE. Modelling them as one chord would hide the difference
    that matters: held together, DELETE becomes Ctrl+Delete and only removes
    one word.
    """
    field = Mock()
    value = [""]
    selected = [False]

    def send_keys(*args):
        if args == (Keys.CONTROL, "a"):
            selected[0] = True
        elif args in [(Keys.DELETE,), (Keys.BACK_SPACE,)]:
            if selected[0]:
                value[0] = ""
                selected[0] = False
        elif args not in [(Keys.TAB,), (Keys.ENTER,)]:
            value[0] += "".join(args)
            selected[0] = False

    field.send_keys.side_effect = send_keys
    field.get_attribute.side_effect = lambda attr: value[0] if attr in {"value", "textContent"} else None
    return field


@pytest.mark.parametrize("body", [
    "Hello\nSecond line",
    RenderedBody(text="Hello\nSecond line", html="<p><b>Hello</b></p><p>Second line</p>",
                 source="fixture.docx", is_html=True),
])
def test_compose_uses_send_keys_even_when_rendered_html_exists(monkeypatch, body):
    monkeypatch.setattr(sender_worker.config, "TO_FIELD", True)
    fields = {key: input_field() for key in ("TO_FIELD", "BCC_FIELD", "SUBJECT_FIELD", "BODY_FIELD")}
    sender = MailSender.__new__(MailSender)
    sender.driver = Mock()
    sender.loc = Mock()
    sender.loc.get_locators.side_effect = lambda key: [("test", key)]
    sender.utils = Mock()
    sender.utils.safe_find_any.side_effect = lambda loc, **kw: fields.get(loc[0][1])
    sender.utils.safe_click_any.return_value = True
    sender._retry_find = Mock(side_effect=lambda key, **kw: fields.get(key))
    sender._safe_action = Mock()
    sender._start_new_mail = Mock(return_value=True)
    sender._handle_unexpected_modal = Mock(return_value=False)
    sender._handle_inline_images_modal = Mock(return_value=False)
    sender._handle_attachment_reminder = Mock(return_value=False)
    sender._handle_missing_subject = Mock(return_value=False)
    sender._wait_for_send_result = Mock(return_value=True)
    sender._clipboard_copy_and_paste = Mock(return_value=True)
    # A regression to either clipboard HTML or JS insertion must be caught.
    sender.html_sender = Mock()

    assert sender._compose_and_send("to@example.test", "bcc@example.test", "Subject", body)

    sender._clipboard_copy_and_paste.assert_called_once_with(
        "bcc@example.test", fields["BCC_FIELD"], use_enter=True
    )
    assert fields["SUBJECT_FIELD"].send_keys.call_args_list == [
        call(Keys.CONTROL, "a"), call(Keys.DELETE), call("Subject"), call(Keys.TAB)
    ]
    assert fields["BODY_FIELD"].send_keys.call_args_list == [
        call(Keys.CONTROL, "a"), call(Keys.DELETE), call("Hello\nSecond line")
    ]
    assert fields["TO_FIELD"].send_keys.call_args_list == [
        call(Keys.CONTROL, "a"), call(Keys.DELETE), call("to@example.test"), call(Keys.ENTER)
    ]
    sender.html_sender.insert.assert_not_called()
    sender.driver.execute_script.assert_not_called()


def test_compose_reports_uncleared_to_field_and_stops_before_send(monkeypatch, capsys):
    monkeypatch.setattr(sender_worker.config, "TO_FIELD", False)
    sender = MailSender.__new__(MailSender)
    sender._safe_action = Mock()
    sender._start_new_mail = Mock(return_value=True)
    sender._retry_find = Mock(return_value=Mock())
    sender._retry_find.return_value.get_attribute.return_value = "previous@example.test"
    sender._fill_recipient_field = Mock()
    sender._click_send = Mock()

    assert sender._compose_and_send("", "bcc@example.test", "Subject", "Body", check_limit=False) is False

    assert "To: the field could not be verified empty" in capsys.readouterr().out
    sender._fill_recipient_field.assert_not_called()
    sender._click_send.assert_not_called()
