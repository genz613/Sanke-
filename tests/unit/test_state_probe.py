"""StateProbe's Python surface: argument shaping and registry filtering."""

from unittest.mock import Mock

from selenium.webdriver.common.by import By

from mail_engine.locators import state_probe


def test_capture_sends_both_maps_in_one_round_trip():
    driver = Mock()
    driver.execute_script.return_value = {
        "url": "https://login.live.com/x", "host": "", "scope": {"kind": "dialog", "active": True},
        "text": "enter the code", "text_len": 14,
        "hits": {"OTP_CODE": ["enter the code"]}, "visible": {"OTP_FIELD": True},
        "fingerprint": "deadbeef",
    }

    snapshot = state_probe.capture(
        driver, {"OTP_CODE": ["enter the code"]}, {"OTP_FIELD": ["input[autocomplete='one-time-code']"]}
    )

    driver.execute_script.assert_called_once()
    args = driver.execute_script.call_args.args
    assert args[0] is state_probe.PROBE_JS
    assert args[1] == {"OTP_CODE": ["enter the code"]}
    assert args[2] == {"OTP_FIELD": ["input[autocomplete='one-time-code']"]}
    # host is derived when the page could not report one
    assert snapshot["host"] == "login.live.com"


def test_capture_tolerates_a_document_that_returns_nothing():
    driver = Mock()
    driver.execute_script.return_value = None

    snapshot = state_probe.capture(driver, {})

    assert snapshot["scope"] == {"kind": None, "active": False}
    assert snapshot["hits"] == {} and snapshot["visible"] == {}
    assert snapshot["text_len"] == 0


def test_capture_fills_missing_keys_rather_than_raising():
    driver = Mock()
    driver.execute_script.return_value = {"url": "https://login.live.com/y"}

    snapshot = state_probe.capture(driver, {})

    assert set(snapshot) == set(state_probe.EMPTY_SNAPSHOT)
    assert snapshot["host"] == "login.live.com"


def test_css_probes_skip_xpath_and_omit_keys_with_no_css():
    locators = Mock()
    locators.get_locators_safe.side_effect = lambda key: {
        "PASSWORD_FIELD": [(By.CSS_SELECTOR, "#passwordEntry"), (By.XPATH, "//input")],
        "SIGN_IN": [(By.XPATH, "//a")],
    }[key]

    probes = state_probe.css_probes_for(locators, ["PASSWORD_FIELD", "SIGN_IN"])

    assert probes == {"PASSWORD_FIELD": ["#passwordEntry"]}   # SIGN_IN omitted, not False
