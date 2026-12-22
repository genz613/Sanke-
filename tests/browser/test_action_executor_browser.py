"""The container guarantee, against real DOM. Opt in with OUTLOOK_UI_BROWSER_TESTS=1.

Synthetic pages only. The property under test is the one the old overlay sweep
holds by convention and the executor must hold structurally: **the element that
gets clicked is inside the container the act names**, whatever the locator
looks like.
"""

import os
from pathlib import Path
from urllib.parse import quote

import pytest
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.firefox.options import Options
from selenium.webdriver.firefox.service import Service

from mail_engine.locators.action_executor import (
    NO_CONTAINER,
    NOT_FOUND,
    OK,
    OUT_OF_CONTAINER,
    ActionExecutor,
)

pytestmark = pytest.mark.skipif(os.getenv("OUTLOOK_UI_BROWSER_TESTS") != "1", reason="opt-in offline Firefox tests")

CARD_XPATH = "//*[@role='dialog'][.//h1[normalize-space()='Download the free app']]"


class FakeLocators:
    """Registry stub so these tests pin executor behaviour, not XPath authoring."""

    def __init__(self, table):
        self.table = table

    def get_locators_safe(self, key):
        return self.table.get(key, [])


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


# A decoy Close sits OUTSIDE the card, exactly like the stray controls the old
# sweep's duplicated XPaths exist to avoid.
DECOY_PAGE = '''
  <button id="decoy" aria-label="Close" onclick="this.dataset.clicked='yes'">Close</button>
  <div role="dialog"><h1>Download the free app</h1>
    <button id="real" aria-label="Close" onclick="this.dataset.clicked='yes'">Close</button>
  </div>'''


def test_relative_locator_clicks_inside_the_container_not_the_decoy(browser):
    page(browser, DECOY_PAGE)
    executor = ActionExecutor(browser, FakeLocators({
        "CARD": [(By.XPATH, CARD_XPATH)],
        "CARD_CLOSE": [(By.CSS_SELECTOR, "button[aria-label='Close']")],
    }))

    result = executor.execute({"kind": "dismiss", "container": "CARD", "locator": "CARD_CLOSE"})

    assert result.status == OK
    assert browser.find_element("id", "real").get_attribute("data-clicked") == "yes"
    assert browser.find_element("id", "decoy").get_attribute("data-clicked") is None


def test_absolute_locator_embedding_the_container_still_works(browser):
    """Today's locator style: the action key repeats the whole container XPath."""
    page(browser, DECOY_PAGE)
    executor = ActionExecutor(browser, FakeLocators({
        "CARD": [(By.XPATH, CARD_XPATH)],
        "CARD_CLOSE": [(By.XPATH, CARD_XPATH + "//button[@aria-label='Close']")],
    }))

    result = executor.execute({"kind": "dismiss", "container": "CARD", "locator": "CARD_CLOSE"})

    assert result.status == OK
    assert browser.find_element("id", "real").get_attribute("data-clicked") == "yes"
    assert browser.find_element("id", "decoy").get_attribute("data-clicked") is None


def test_a_page_wide_close_outside_the_card_is_refused(browser):
    """The guarantee: present on the page is not the same as inside the card."""
    page(browser, '''
      <button id="decoy" aria-label="Close" onclick="this.dataset.clicked='yes'">Close</button>
      <div role="dialog"><h1>Download the free app</h1><p>no close control here</p></div>''')
    executor = ActionExecutor(browser, FakeLocators({
        "CARD": [(By.XPATH, CARD_XPATH)],
        "CARD_CLOSE": [(By.CSS_SELECTOR, "button[aria-label='Close']")],
    }))

    result = executor.execute({"kind": "dismiss", "container": "CARD", "locator": "CARD_CLOSE"})

    assert result.status == OUT_OF_CONTAINER
    assert browser.find_element("id", "decoy").get_attribute("data-clicked") is None


def test_absolute_xpath_is_made_relative_before_searching_the_container(browser):
    """`element.find_elements(XPATH, "//x")` searches the document, not the element.

    That trap is how a container guarantee leaks; containment must still hold.
    """
    page(browser, DECOY_PAGE)
    executor = ActionExecutor(browser, FakeLocators({
        "CARD": [(By.XPATH, CARD_XPATH)],
        "CARD_CLOSE": [(By.XPATH, "//button[@aria-label='Close']")],   # matches decoy first
    }))

    result = executor.execute({"kind": "dismiss", "container": "CARD", "locator": "CARD_CLOSE"})

    assert result.status == OK
    assert browser.find_element("id", "real").get_attribute("data-clicked") == "yes"
    assert browser.find_element("id", "decoy").get_attribute("data-clicked") is None


def test_missing_container_is_reported_without_clicking_anything(browser):
    page(browser, '<button id="decoy" aria-label="Close">Close</button>')
    executor = ActionExecutor(browser, FakeLocators({
        "CARD": [(By.XPATH, CARD_XPATH)],
        "CARD_CLOSE": [(By.CSS_SELECTOR, "button[aria-label='Close']")],
    }))

    result = executor.execute({"kind": "dismiss", "container": "CARD", "locator": "CARD_CLOSE"})

    assert result.status == NO_CONTAINER
    assert browser.find_element("id", "decoy").get_attribute("data-clicked") is None


def test_fill_writes_into_the_field_the_act_names(browser):
    page(browser, '<form><input id="pw" type="password"></form>')
    executor = ActionExecutor(browser, FakeLocators({"PASSWORD_FIELD": [(By.CSS_SELECTOR, "#pw")]}))

    result = executor.execute(
        {"kind": "fill", "locator": "PASSWORD_FIELD", "from": "password"},
        {"password": "hunter2"},
    )

    assert result.status == OK
    assert browser.find_element("id", "pw").get_attribute("value") == "hunter2"


def test_fill_without_a_supplied_value_does_not_type(browser):
    page(browser, '<form><input id="pw" type="password" value="keep"></form>')
    executor = ActionExecutor(browser, FakeLocators({"PASSWORD_FIELD": [(By.CSS_SELECTOR, "#pw")]}))

    result = executor.execute({"kind": "fill", "locator": "PASSWORD_FIELD", "from": "password"}, {})

    assert result.status == NOT_FOUND
    assert browser.find_element("id", "pw").get_attribute("value") == "keep"


def test_document_lookup_skips_hidden_and_disabled_duplicates(browser):
    page(browser, '''
      <button class="next" id="hidden" style="display:none" onclick="this.dataset.clicked='yes'">Next</button>
      <button class="next" id="disabled" disabled onclick="this.dataset.clicked='yes'">Next</button>
      <button class="next" id="live" onclick="this.dataset.clicked='yes'">Next</button>''')
    executor = ActionExecutor(browser, FakeLocators({"NEXT": [(By.CSS_SELECTOR, ".next")]}))

    assert executor.execute({"kind": "click", "locator": "NEXT"}).status == OK
    assert browser.find_element("id", "live").get_attribute("data-clicked") == "yes"
    assert browser.find_element("id", "disabled").get_attribute("data-clicked") is None


def test_container_lookup_skips_disabled_duplicate(browser):
    page(browser, '''
      <div role="dialog"><h1>Download the free app</h1>
        <button class="close" id="disabled" aria-disabled="true" onclick="this.dataset.clicked='yes'">Close</button>
        <button class="close" id="live" onclick="this.dataset.clicked='yes'">Close</button>
      </div>''')
    executor = ActionExecutor(browser, FakeLocators({
        "CARD": [(By.XPATH, CARD_XPATH)],
        "CARD_CLOSE": [(By.CSS_SELECTOR, ".close")],
    }))

    assert executor.execute({"kind": "dismiss", "container": "CARD", "locator": "CARD_CLOSE"}).status == OK
    assert browser.find_element("id", "live").get_attribute("data-clicked") == "yes"
    assert browser.find_element("id", "disabled").get_attribute("data-clicked") is None


def test_fill_then_click_uses_the_native_button(browser):
    page(browser, '''
      <form><input id="email"><button id="next" type="button"
        onclick="this.dataset.value=document.getElementById('email').value">Next</button></form>''')
    executor = ActionExecutor(browser, FakeLocators({
        "EMAIL": [(By.CSS_SELECTOR, "#email")],
        "NEXT": [(By.CSS_SELECTOR, "#next")],
    }))

    result = executor.execute({"kind": "fill", "locator": "EMAIL", "from": "email",
                               "then_click": "NEXT"}, {"email": "a@example.test"})

    assert result.status == OK
    assert browser.find_element("id", "next").get_attribute("data-value") == "a@example.test"


def test_then_click_stays_inside_the_declared_container(browser):
    page(browser, '''
      <button class="next" id="decoy" onclick="this.dataset.clicked='yes'">Next</button>
      <form id="login"><input id="email">
        <button class="next" id="real" type="button" onclick="this.dataset.clicked='yes'">Next</button>
      </form>''')
    executor = ActionExecutor(browser, FakeLocators({
        "FORM": [(By.CSS_SELECTOR, "#login")],
        "EMAIL": [(By.CSS_SELECTOR, "#email")],
        "NEXT": [(By.CSS_SELECTOR, ".next")],
    }))

    result = executor.execute({"kind": "fill", "container": "FORM",
                               "locator": "EMAIL", "from": "email", "then_click": "NEXT"},
                              {"email": "a@example.test"})

    assert result.status == OK
    assert browser.find_element("id", "real").get_attribute("data-clicked") == "yes"
    assert browser.find_element("id", "decoy").get_attribute("data-clicked") is None


def test_shipped_dismiss_states_resolve_against_their_real_locators(browser):
    """states.json dismiss acts must name keys that actually exist and scope."""
    from mail_engine.locators import Locators, StateRegistry

    registry, locators = StateRegistry(), Locators()
    dismissals = [
        (name, rule["act"]) for name, rule in registry.rules().items()
        if (rule.get("act") or {}).get("kind") == "dismiss"
    ]
    assert dismissals, "no dismiss states to check"

    page(browser, '<p>nothing here</p>')
    executor = ActionExecutor(browser, locators)
    for name, act in dismissals:
        assert locators.get_locators_safe(act["container"]), f"{name}: bad container key"
        assert locators.get_locators_safe(act["locator"]), f"{name}: bad locator key"
        # Nothing on the page, so every one must decline rather than misfire.
        assert executor.execute(act).status == NO_CONTAINER
