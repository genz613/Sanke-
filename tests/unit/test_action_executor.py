"""ActionExecutor contract, browser-free. Real-DOM containment is opt-in."""

from unittest.mock import Mock

import pytest
from selenium.common.exceptions import ElementClickInterceptedException
from selenium.webdriver.common.by import By

from mail_engine.locators.action_executor import (
    NOT_FOUND,
    NOT_INTERACTABLE,
    OK,
    UNSUPPORTED,
    ActionExecutor,
)


class FakeLocators:
    def __init__(self, table):
        self.table = table

    def get_locators_safe(self, key):
        return self.table.get(key, [])


def executor(table, **driver_kwargs):
    driver = Mock(**driver_kwargs)
    return ActionExecutor(driver, FakeLocators(table)), driver


@pytest.mark.parametrize("kind", ["terminal", "done"])
def test_non_browser_kinds_do_nothing_and_say_so(kind):
    runner, driver = executor({})

    result = runner.execute({"kind": kind, "condition": "blocked"})

    assert result.status == OK
    driver.find_elements.assert_not_called()


def test_unknown_kind_is_reported_not_guessed():
    runner, _ = executor({})

    assert runner.execute({"kind": "teleport"}).status == UNSUPPORTED


def test_act_without_a_locator_is_refused():
    runner, _ = executor({})

    assert runner.execute({"kind": "click"}).status == NOT_FOUND


def test_unknown_locator_key_is_refused_before_touching_the_driver():
    runner, driver = executor({})

    result = runner.execute({"kind": "click", "locator": "GHOST"})

    assert result.status == NOT_FOUND
    driver.find_elements.assert_not_called()


def test_click_without_a_container_uses_the_document():
    element = Mock()
    runner, driver = executor({"NEXT": [(By.CSS_SELECTOR, "#next")]})
    driver.find_elements.return_value = [element]

    result = runner.execute({"kind": "click", "locator": "NEXT"})

    assert result.status == OK and result.action == "click NEXT"
    element.click.assert_called_once()


def test_click_skips_hidden_and_disabled_duplicates():
    hidden, disabled, live = Mock(), Mock(), Mock()
    hidden.is_displayed.return_value = False
    disabled.is_enabled.return_value = False
    runner, driver = executor({"NEXT": [(By.CSS_SELECTOR, "#next")]})
    driver.find_elements.return_value = [hidden, disabled, live]

    assert runner.execute({"kind": "click", "locator": "NEXT"}).status == OK
    hidden.click.assert_not_called()
    disabled.click.assert_not_called()
    live.click.assert_called_once()


def test_fill_then_click_is_one_declared_action_in_order():
    field, button = Mock(), Mock()
    events = []
    field.clear.side_effect = lambda: events.append("clear")
    field.send_keys.side_effect = lambda value: events.append(f"fill {value}")
    button.click.side_effect = lambda: events.append("click")
    runner, driver = executor({
        "EMAIL": [(By.CSS_SELECTOR, "#email")],
        "NEXT": [(By.CSS_SELECTOR, "#next")],
    })
    driver.find_elements.side_effect = lambda by, value: [field] if value == "#email" else [button]

    result = runner.execute({"kind": "fill", "locator": "EMAIL", "from": "email",
                             "then_click": "NEXT"}, {"email": "a@example.test"})

    assert result.status == OK
    assert events == ["clear", "fill a@example.test", "click"]


def test_then_click_failure_is_not_reported_as_success():
    field = Mock()
    runner, driver = executor({"EMAIL": [(By.CSS_SELECTOR, "#email")]})
    driver.find_elements.return_value = [field]

    result = runner.execute({"kind": "fill", "locator": "EMAIL", "from": "email",
                             "then_click": "MISSING"}, {"email": "a@example.test"})

    assert result.status == NOT_FOUND
    field.send_keys.assert_called_once_with("a@example.test")


def test_an_intercepted_click_is_reported_rather_than_retried_here():
    element = Mock()
    element.click.side_effect = ElementClickInterceptedException("covered")
    runner, driver = executor({"NEXT": [(By.CSS_SELECTOR, "#next")]})
    driver.find_elements.return_value = [element]

    result = runner.execute({"kind": "click", "locator": "NEXT"})

    assert result.status == NOT_INTERACTABLE
    assert "ElementClickIntercepted" in result.detail


def test_fill_clears_before_typing():
    element = Mock()
    runner, driver = executor({"PW": [(By.CSS_SELECTOR, "#pw")]})
    driver.find_elements.return_value = [element]

    result = runner.execute({"kind": "fill", "locator": "PW", "from": "password"},
                            {"password": "secret"})

    assert result.status == OK
    element.clear.assert_called_once()
    element.send_keys.assert_called_once_with("secret")


@pytest.mark.parametrize("value,expected", [
    ((By.XPATH, "//button"), ".//button"),
    ((By.XPATH, "/html/button"), "./html/button"),
    ((By.XPATH, ".//button"), ".//button"),
    ((By.CSS_SELECTOR, "button"), "button"),
])
def test_absolute_xpath_is_rewritten_relative_for_container_search(value, expected):
    """Otherwise element.find_elements(XPATH, "//x") searches the whole document."""
    assert ActionExecutor._relative(*value) == expected
