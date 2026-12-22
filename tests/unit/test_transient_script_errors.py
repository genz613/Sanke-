"""A document unloading mid-lookup must not fail the account.

Firefox evaluates locators in page script, so `find_elements` can raise
JavascriptException while a document is being replaced — which Microsoft's auth
flow does constantly. That means "the DOM moved, look again", the same as a
stale element. Before this, it escaped every handler and surfaced as
"Login browser/connection failure: JavascriptException".
"""

from unittest.mock import Mock

import pytest
from selenium.common.exceptions import JavascriptException, StaleElementReferenceException
from selenium.webdriver.common.by import By

from mail_engine.auth import login_checker
from mail_engine.auth.login_checker import Login
from mail_engine.auth.login_utils import LoginUtils

LOCATORS = [(By.XPATH, "//h1"), (By.CSS_SELECTOR, "h1")]


def visible_element():
    element = Mock()
    element.id = "e1"
    element.is_displayed.return_value = True
    element.is_enabled.return_value = True
    element.get_attribute.return_value = None
    element.size = {"width": 10, "height": 10}
    element.rect = {"width": 10, "height": 10}
    return element


def utils(find_elements):
    driver = Mock()
    driver.find_elements.side_effect = find_elements
    helper = LoginUtils(driver)
    helper._visible = lambda _: True
    return helper, driver


@pytest.mark.parametrize("error", [
    JavascriptException("TypeError: can't access dead object"),
    StaleElementReferenceException("node detached"),
])
def test_a_transient_lookup_error_skips_that_strategy(error):
    element = visible_element()
    helper, _ = utils([error, [element]])

    assert next(helper._candidates(LOCATORS), None) is element


def test_a_persistent_script_error_yields_nothing_rather_than_raising():
    helper, _ = utils(JavascriptException("dead object"))

    assert list(helper._candidates(LOCATORS)) == []


def test_safe_find_any_returns_none_instead_of_propagating():
    helper, _ = utils(JavascriptException("dead object"))

    assert helper.safe_find_any(LOCATORS, timeout=0) is None


def test_the_stage_loop_keeps_polling_through_a_transient_error(monkeypatch):
    """The regression: one bad poll must not end the whole login attempt."""
    monkeypatch.setattr(login_checker.time, "sleep", lambda _: None)
    login = Login(Mock())
    login._log_post_login_diagnostics = Mock()

    calls = []

    def terminal():
        calls.append(1)
        if len(calls) == 1:
            raise JavascriptException("dead object")
        return False

    login._terminal_login_state = terminal
    predicate = Mock(side_effect=[False, True])

    assert login._wait_for_stage(predicate, 5, "password choice") is True
    assert len(calls) >= 2                      # polled again instead of aborting


def test_a_persistent_script_error_still_ends_as_a_normal_timeout(monkeypatch):
    """Tolerating it must not turn a real problem into an infinite loop."""
    clock = iter([0, 0, 1, 2, 3, 99])
    monkeypatch.setattr(login_checker.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(login_checker.time, "sleep", lambda _: None)
    login = Login(Mock())
    login._log_post_login_diagnostics = Mock()
    login._terminal_login_state = Mock(side_effect=JavascriptException("dead object"))
    login._check_any_locator = Mock(return_value=False)

    assert login._wait_for_stage(lambda: False, 5, "password choice") is False
    login._log_post_login_diagnostics.assert_called_once_with("password choice")
