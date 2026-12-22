"""Compose reuse and field clearing against real DOM. Opt in with OUTLOOK_UI_BROWSER_TESTS=1.

Synthetic compose surfaces only — no Outlook DOM, no account, no send.
"""

import os
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import quote

import pytest
from selenium import webdriver
from selenium.webdriver.firefox.options import Options
from selenium.webdriver.firefox.service import Service

from mail_engine.auth.login_utils import LoginUtils
from mail_engine.automation import sender_worker
from mail_engine.automation.sender_worker import MailSender
from mail_engine.config import config
from mail_engine.locators import Locators
from mail_engine.utils.selenium_input import clear_input

pytestmark = pytest.mark.skipif(os.getenv("OUTLOOK_UI_BROWSER_TESTS") != "1", reason="opt-in offline Firefox tests")

# "New mail" renders the editor after a delay the caller's timeout will miss.
LATE_COMPOSE = '''
  <button aria-label="New mail" onclick="setTimeout(function(){
    document.getElementById('surface').innerHTML =
      '<input aria-label=\\'To\\'><input aria-label=\\'Bcc\\'>' +
      '<input aria-label=\\'Subject\\'>' +
      '<div contenteditable=\\'true\\' role=\\'textbox\\' aria-label=\\'Message body\\'></div>';
  }, 2000)">New mail</button>
  <div id="surface"></div>'''

# A leftover draft from a previous batch: recipients already in Bcc.
POPULATED_COMPOSE = '''
  <button id="newmail" aria-label="New mail" onclick="this.dataset.clicked='yes'">New mail</button>
  <div id="surface">
    <input aria-label="To" value="old@example.test">
    <input aria-label="Bcc" value="someone@example.test">
    <input aria-label="Subject" value="Previous batch">
    <div contenteditable="true" role="textbox" aria-label="Message body">old body</div>
  </div>'''

BLANK_COMPOSE = '''
  <button id="newmail" aria-label="New mail" onclick="this.dataset.clicked='yes'">New mail</button>
  <div id="surface">
    <input aria-label="To">
    <input aria-label="Bcc">
    <input aria-label="Subject">
    <div contenteditable="true" role="textbox" aria-label="Message body"></div>
  </div>'''

NO_COMPOSE = '''
  <button id="newmail" aria-label="New mail" onclick="
    this.dataset.clicked='yes';
    document.getElementById('surface').innerHTML =
      '<input aria-label=\\'To\\'><input aria-label=\\'Bcc\\'>' +
      '<input aria-label=\\'Subject\\'>' +
      '<div contenteditable=\\'true\\' role=\\'textbox\\' aria-label=\\'Message body\\'></div>';
  ">New mail</button>
  <div id="surface"></div>'''

RIBBON_MENU_COMPOSE = '''
  <nav><button aria-label="Mail" onclick="this.dataset.clicked='yes'">Mail</button></nav>
  <div role="toolbar" aria-label="Home">
    <button aria-label="RIBBON_LABEL" aria-haspopup="menu"
      onclick="document.getElementById('new-items').hidden = false">RIBBON_LABEL</button>
  </div>
  <div id="new-items" role="menu" hidden>
    <button role="menuitem" aria-label="Mail" onclick="
      this.parentElement.hidden = true;
      document.getElementById('surface').innerHTML =
        '<div contenteditable=\\'true\\' role=\\'textbox\\' aria-label=\\'Message body\\'></div>';
    ">Mail</button>
    <button role="menuitem">Calendar event</button>
  </div>
  <div id="surface"></div>'''

MULTIWORD_BODY = '''
  <div id="surface">
    <input aria-label="Subject" value="s">
    <div contenteditable="true" role="textbox" aria-label="Message body">one two three four</div>
  </div>'''


@pytest.fixture(scope="module")
def browser():
    root = Path(__file__).resolve().parents[2]
    options = Options()
    options.add_argument("-headless")
    driver = webdriver.Firefox(service=Service(str(root / "drivers" / "geckodriver.exe")), options=options)
    yield driver
    driver.quit()


def sender_on(browser, html):
    browser.get("data:text/html;charset=utf-8," + quote(html))
    sender = MailSender.__new__(MailSender)
    sender.driver = browser
    sender.utils = LoginUtils(browser)
    sender.loc = Locators()
    sender._mailbox_recoveries = 0
    return sender


def test_blank_editor_is_reused_without_clicking_new_mail(browser, monkeypatch):
    monkeypatch.setattr(sender_worker, "UI_COMPOSE_TIMEOUT", 2)
    sender = sender_on(browser, BLANK_COMPOSE)

    assert sender._start_new_mail() is True
    assert browser.find_element("id", "newmail").get_attribute("data-clicked") is None


def test_populated_editor_is_reused_without_clicking_new_mail(browser, monkeypatch):
    monkeypatch.setattr(sender_worker, "UI_COMPOSE_TIMEOUT", 2)
    sender = sender_on(browser, POPULATED_COMPOSE)

    assert sender._start_new_mail() is True
    assert browser.find_element("id", "newmail").get_attribute("data-clicked") is None


def test_new_mail_is_clicked_when_no_editor_exists(browser, monkeypatch):
    monkeypatch.setattr(sender_worker, "UI_COMPOSE_TIMEOUT", 2)
    sender = sender_on(browser, NO_COMPOSE)

    assert sender._start_new_mail() is True
    assert browser.find_element("id", "newmail").get_attribute("data-clicked") == "yes"


@pytest.mark.parametrize("ribbon_label", ["New", "New mail"])
def test_new_ribbon_menu_opens_the_compose_editor(browser, monkeypatch, ribbon_label):
    monkeypatch.setattr(sender_worker, "UI_COMPOSE_TIMEOUT", 2)
    sender = sender_on(browser, RIBBON_MENU_COMPOSE.replace("RIBBON_LABEL", ribbon_label))
    sender._open_compose_via_shortcut = Mock()

    assert sender._mailbox_is_ready(timeout=0)
    assert sender._start_new_mail()
    assert browser.find_element("css selector", "nav button").get_attribute("data-clicked") is None
    sender._open_compose_via_shortcut.assert_not_called()


@pytest.mark.parametrize("fill_to", [False, True])
def test_reused_draft_replaces_all_fields_before_send(browser, monkeypatch, fill_to):
    sender = sender_on(browser, POPULATED_COMPOSE)
    monkeypatch.setattr(config, "TO_FIELD", fill_to)
    sender._recovery_enabled = False
    sender._click_send = Mock(return_value=False)  # observe fields without sending
    sender._clipboard_copy_and_paste = lambda text, element, **kw: (
        clear_input(element) and (element.send_keys(text) or True)
    )

    assert sender._compose_and_send(
        "newto@example.test", "newbcc@example.test", "New subject", "New body"
    ) is False
    assert sender._click_send.call_count == 1
    assert browser.find_element("id", "newmail").get_attribute("data-clicked") is None
    assert browser.find_element("css selector", "input[aria-label='To']").get_attribute("value") == (
        "newto@example.test" if fill_to else ""
    )
    assert browser.find_element("css selector", "input[aria-label='Bcc']").get_attribute("value") == "newbcc@example.test"
    assert browser.find_element("css selector", "input[aria-label='Subject']").get_attribute("value") == "New subject"
    assert browser.find_element("css selector", "[aria-label='Message body']").text == "New body"


def test_clear_input_empties_a_contenteditable_body_completely(browser):
    """Regression: the body used to keep everything but its first word.

    ``send_keys(CONTROL, "a", DELETE)`` holds CONTROL for the whole call, so
    DELETE arrived as Ctrl+Delete — "delete one word forward". A plain <input>
    still ended up empty, which hid the bug, but the message body kept its old
    text for the next paste to append to.
    """
    sender = sender_on(browser, POPULATED_COMPOSE)
    body = sender.utils.safe_find_any(sender.loc.get_locators("BODY_FIELD"), timeout=0)

    assert clear_input(body) is True
    assert (body.text or "").strip() == ""


def test_clear_input_empties_a_multi_word_body(browser):
    sender = sender_on(browser, MULTIWORD_BODY)
    body = sender.utils.safe_find_any(sender.loc.get_locators("BODY_FIELD"), timeout=0)

    assert clear_input(body) is True
    assert (body.text or "").strip() == ""


def test_clear_input_empties_the_bcc_box(browser):
    """The box that matters most: stale recipients must not survive a clear."""
    sender = sender_on(browser, POPULATED_COMPOSE)
    bcc = sender.utils.safe_find_any(sender.loc.get_locators("BCC_FIELD"), timeout=0)

    assert clear_input(bcc) is True
    assert (bcc.get_attribute("value") or "").strip() == ""


def test_no_send_check_fills_every_field_and_never_touches_send(browser, monkeypatch):
    """send=False is the draft-only check used against a real mailbox: no ledger, no Send click."""
    sender = sender_on(browser, BLANK_COMPOSE)
    monkeypatch.setattr(config, "TO_FIELD", False)
    sender._recovery_enabled = False
    sender._batch_ledger = None
    sender._click_send = Mock(side_effect=AssertionError("Send must not be clicked"))
    sender._clipboard_copy_and_paste = lambda text, element, **kw: (
        clear_input(element) and (element.send_keys(text) or True)
    )

    assert sender._compose_and_send("", "me@example.test", "Draft subject", "Draft body",
                                    check_limit=False, send=False) == "DRAFT_READY"
    sender._click_send.assert_not_called()
    assert browser.find_element("css selector", "input[aria-label='Subject']").get_attribute("value") == "Draft subject"
    assert browser.find_element("css selector", "[aria-label='Message body']").text == "Draft body"
