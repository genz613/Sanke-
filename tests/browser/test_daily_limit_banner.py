"""Outlook's real sending-limit banner must be recognised.

The live wording is:

    "To help deter spammers, Outlook.com limits the number of messages that can
     be sent in one day. Your message was saved in your Drafts folder."

None of the phrases the locator originally looked for ("daily limit",
"sending limit", "too many messages", ...) appear in it, so the bot sent into
the limit without ever noticing: no L(...) on the row, and every later message
quietly saved to Drafts instead of going out.
"""

import os
from pathlib import Path
from urllib.parse import quote

import pytest
from selenium import webdriver
from selenium.webdriver.firefox.options import Options
from selenium.webdriver.firefox.service import Service

from mail_engine.automation.sender_worker import MailSender
from mail_engine.auth.login_utils import LoginUtils
from mail_engine.locators import Locators

pytestmark = pytest.mark.skipif(os.getenv("OUTLOOK_UI_BROWSER_TESTS") != "1", reason="opt-in offline Firefox tests")

BANNER_TEXT = ("To help deter spammers, Outlook.com limits the number of messages "
               "that can be sent in one day. Your message was saved in your Drafts folder.")

COMPOSE = '''
  <div id="banner" %s>%s</div>
  <button aria-label="Send">Send</button>
  <input aria-label="To"><input aria-label="Cc"><input aria-label="Bcc">
  <input aria-label="Subject" value="Monthly billing update">
  <div contenteditable="true" role="textbox" aria-label="Message body">%s</div>'''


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
    return sender


@pytest.mark.parametrize("attrs", ['role="alert"', 'role="status"', ''])
def test_the_real_banner_is_detected_with_or_without_a_role(browser, attrs):
    """The banner is not guaranteed to carry role=alert, so do not rely on it."""
    sender = sender_on(browser, COMPOSE % (attrs, BANNER_TEXT, "Option 1: One-Time Settlement Plan"))

    assert sender._check_daily_limit() is True


def test_the_banner_classifies_as_limit_reached(browser):
    sender = sender_on(browser, COMPOSE % ('role="alert"', BANNER_TEXT, "body text"))

    assert sender._inspect_send_failure() == "LIMIT_REACHED"


def test_a_clean_compose_is_not_a_limit(browser):
    sender = sender_on(browser, COMPOSE % ('', '', "Option 1: One-Time Settlement Plan"))

    assert sender._check_daily_limit() is False


def test_the_same_wording_typed_into_the_body_is_not_a_limit(browser):
    """Only Outlook's own notice counts, never text the message happens to hold."""
    sender = sender_on(browser, COMPOSE % ('', '', BANNER_TEXT))

    assert sender._check_daily_limit() is False


@pytest.mark.parametrize("wording", [
    "You've reached your daily limit for sending messages.",
    "You have exceeded the maximum number of messages you can send.",
    "You are sending too many messages.",
])
def test_the_older_wordings_still_match(browser, wording):
    """Adding the new phrases must not drop the ones that already worked."""
    sender = sender_on(browser, COMPOSE % ('role="alert"', wording, "body"))

    assert sender._check_daily_limit() is True
