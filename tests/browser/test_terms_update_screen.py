"""Microsoft's "We're updating our terms" screen must be clicked through.

Login was stalling on account.live.com/tou/accrue — the terms-of-service
acknowledgement — for the full 120s post-login window and then failing as a
generic login failure. It is an ordinary interstitial, like "Stay signed in?",
and its Next button just needs clicking.
"""

import os
from pathlib import Path
from urllib.parse import quote

import pytest
from selenium import webdriver
from selenium.webdriver.firefox.options import Options
from selenium.webdriver.firefox.service import Service

from mail_engine.auth.login_utils import LoginUtils
from mail_engine.locators import Locators

pytestmark = pytest.mark.skipif(os.getenv("OUTLOOK_UI_BROWSER_TESTS") != "1", reason="opt-in offline Firefox tests")

# The card from the screenshot, plus a decoy Next elsewhere on the page.
TERMS_SCREEN = '''
  <button id="decoy">Next</button>
  <div role="dialog">
    <h1>We're updating our terms</h1>
    <p>As part of our efforts to improve your Microsoft experience, we wanted to
       let you know that we have updated the Microsoft Services Agreement.</p>
    <button id="terms-next" onclick="this.dataset.clicked='yes'">Next</button>
    <a>Learn more about these updates</a>
  </div>'''


@pytest.fixture(scope="module")
def browser():
    root = Path(__file__).resolve().parents[2]
    options = Options()
    options.add_argument("-headless")
    driver = webdriver.Firefox(service=Service(str(root / "drivers" / "geckodriver.exe")), options=options)
    yield driver
    driver.quit()


def page(browser, html):
    browser.get("data:text/html;charset=utf-8," + quote(html))
    return LoginUtils(browser), Locators()


def test_next_is_found_only_inside_the_terms_card(browser):
    utils, loc = page(browser, TERMS_SCREEN)

    found = utils.safe_find_any(loc.get_locators("TERMS_UPDATE_NEXT"), timeout=0)

    assert found is not None
    assert found.get_attribute("id") == "terms-next"    # not the decoy


def test_clicking_it_presses_the_terms_next_not_the_decoy(browser):
    utils, loc = page(browser, TERMS_SCREEN)

    assert utils.safe_click_any(loc.get_locators("TERMS_UPDATE_NEXT"), timeout=1) is True
    assert browser.find_element("id", "terms-next").get_attribute("data-clicked") == "yes"
    assert browser.find_element("id", "decoy").get_attribute("data-clicked") is None


def test_a_plain_next_button_without_the_terms_card_is_ignored(browser):
    """A Next anywhere else must never match — only the terms screen counts."""
    utils, loc = page(browser, '<div><h1>Some other step</h1><button>Next</button></div>')

    assert utils.safe_find_any(loc.get_locators("TERMS_UPDATE_NEXT"), timeout=0) is None


def test_the_agreement_wording_variant_also_matches(browser):
    utils, loc = page(browser, '''
      <div role="dialog">
        <h1>Updated the Microsoft Services Agreement</h1>
        <button id="terms-next">Next</button>
      </div>''')

    found = utils.safe_find_any(loc.get_locators("TERMS_UPDATE_NEXT"), timeout=0)
    assert found is not None and found.get_attribute("id") == "terms-next"
