"""Cohort flag, engine dispatch, and the no-mid-attempt-fallback rule."""

import json
from importlib import import_module
from unittest.mock import Mock

import pytest

from mail_engine.auth import login_checker
from mail_engine.auth.login_checker import Login
from mail_engine.auth.login_result import (
    BLOCKED,
    NEED_VERIFICATION,
    RETRYABLE_FAILURE,
    SUCCESS,
    LoginResult,
)
from mail_engine.config import (
    LOGIN_MODE_LEGACY,
    LOGIN_MODE_STATE,
    ConfigurationError,
    validate_navigation_mode,
)
from mail_engine.recovery.exceptions import AccountBlockedError, NeedsVerificationError


# ----------------------------------------------------------------- the flag
@pytest.mark.parametrize("value,expected", [
    ("legacy", LOGIN_MODE_LEGACY),
    ("state", LOGIN_MODE_STATE),
    ("  STATE  ", LOGIN_MODE_STATE),
    (None, LOGIN_MODE_LEGACY),          # unset means legacy
])
def test_recognised_modes_are_accepted(value, expected):
    assert validate_navigation_mode(value) == expected


@pytest.mark.parametrize("value", ["navigator", "state-engine", "true", "on", "1", "new"])
def test_an_unrecognised_mode_is_a_configuration_error(value):
    """Accidentally activating the new engine is worse than failing loudly."""
    with pytest.raises(ConfigurationError, match="LOGIN_NAVIGATION_MODE"):
        validate_navigation_mode(value)


def test_the_default_is_legacy():
    from mail_engine.config import config

    assert config.LOGIN_NAVIGATION_MODE == LOGIN_MODE_LEGACY


@pytest.mark.parametrize("mode", ["state", "invalid"])
def test_settings_json_navigation_mode_reaches_live_config(tmp_path, monkeypatch, mode):
    """A listed setting must survive ConfigManager's accepted-key filter."""
    module = import_module("mail_engine.config")
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"login_navigation_mode": mode}), encoding="utf-8")
    monkeypatch.setattr(module, "get_config_path", lambda: str(path))
    live = Mock()
    monkeypatch.setattr(module, "config", live)
    proxy = import_module("mail_engine.automation.proxy_handler")
    monkeypatch.setattr(proxy, "configure", Mock())
    manager = object.__new__(module.ConfigManager)
    manager._initialized = False
    manager.__init__()

    assert manager.get("login_navigation_mode") == mode
    if mode == "invalid":
        with pytest.raises(ConfigurationError, match="LOGIN_NAVIGATION_MODE"):
            manager.sync_to_app_config()
    else:
        manager.sync_to_app_config()
        assert live.LOGIN_NAVIGATION_MODE == LOGIN_MODE_STATE


# -------------------------------------------------------------- dispatching
def build(monkeypatch, mode):
    monkeypatch.setattr(login_checker.config, "LOGIN_NAVIGATION_MODE", mode)
    login = Login(Mock())
    login._login_legacy = Mock(return_value=False)
    login._login_with_navigator = Mock(return_value=False)
    return login


def test_legacy_mode_runs_only_the_legacy_path(monkeypatch):
    login = build(monkeypatch, LOGIN_MODE_LEGACY)

    login.outlook_login("s@example.test", "pw")

    login._login_legacy.assert_called_once()
    login._login_with_navigator.assert_not_called()


def test_state_mode_runs_only_the_navigator(monkeypatch):
    login = build(monkeypatch, LOGIN_MODE_STATE)

    login.outlook_login("s@example.test", "pw")

    login._login_with_navigator.assert_called_once()
    login._login_legacy.assert_not_called()


def test_a_failing_navigator_never_falls_back_within_the_attempt(monkeypatch):
    """Falling back would drive one live account twice and hide engine defects."""
    monkeypatch.setattr(login_checker.config, "LOGIN_NAVIGATION_MODE", LOGIN_MODE_STATE)
    login = Login(Mock())
    login._login_legacy = Mock(return_value=True)
    monkeypatch.setattr(login_checker, "Login", Login)

    def explode(*_):
        raise RuntimeError("engine defect")

    login.driver.window_handles = []
    monkeypatch.setattr("mail_engine.locators.Navigator", Mock(side_effect=explode))

    assert login.outlook_login("s@example.test", "pw") is False
    login._login_legacy.assert_not_called()
    assert login.result.outcome == RETRYABLE_FAILURE
    assert "state engine failed" in login.result.detail


# ------------------------------------------------------------- the contract
def test_the_external_contract_is_unchanged(monkeypatch):
    """Callers still read a bool plus the three attributes."""
    login = build(monkeypatch, LOGIN_MODE_LEGACY)
    login._login_legacy = Mock(return_value=True)

    assert login.outlook_login("s@example.test", "pw") is True
    assert hasattr(login, "account_blocked") and hasattr(login, "needs_verification")
    assert hasattr(login, "verification_kind")


@pytest.mark.parametrize("blocked,verification,kind,expected", [
    (False, False, None, SUCCESS),
    (True, False, None, BLOCKED),
    (False, True, "otp", NEED_VERIFICATION),
])
def test_result_normalises_each_engine_to_one_vocabulary(monkeypatch, blocked, verification,
                                                         kind, expected):
    login = build(monkeypatch, LOGIN_MODE_LEGACY)

    def legacy(*_):
        login.account_blocked = blocked
        login.needs_verification = verification
        login.verification_kind = kind
        return expected == SUCCESS

    login._login_legacy = legacy
    login.outlook_login("s@example.test", "pw")

    assert login.result.outcome == expected
    assert login.result.verification_kind == (kind or "")


def test_result_is_tagged_with_the_engine_that_ran(monkeypatch):
    for mode in (LOGIN_MODE_LEGACY, LOGIN_MODE_STATE):
        login = build(monkeypatch, mode)
        login.outlook_login("s@example.test", "pw")
        assert login.result.engine == mode


def test_result_records_how_long_recognition_took(monkeypatch):
    clock = iter([100.0, 100.75])
    monkeypatch.setattr(login_checker.time, "monotonic", lambda: next(clock))
    login = build(monkeypatch, LOGIN_MODE_LEGACY)

    login.outlook_login("s@example.test", "pw")

    assert login.result.duration_seconds == pytest.approx(0.75)


def test_telemetry_is_flat_and_leaks_no_engine_objects(monkeypatch):
    login = build(monkeypatch, LOGIN_MODE_STATE)
    login._login_with_navigator = Mock(return_value=False)
    login.outlook_login("s@example.test", "pw")

    record = login.result.as_telemetry()

    assert set(record) == {"outcome", "engine", "verification_kind",
                           "duration_seconds", "error", "detail"}
    assert all(isinstance(v, (str, float, int)) for v in record.values())


def test_login_result_does_not_expose_engine_internals():
    import mail_engine.auth.login_result as module

    body = open(module.__file__, encoding="utf-8").read().split('"""', 2)[-1]
    for leaked in ("Resolution", "ProgressDecision", "snapshot", "fingerprint", "resolver"):
        assert leaked not in body


@pytest.mark.parametrize("error,attribute", [
    (AccountBlockedError(), "blocked"),
    (NeedsVerificationError(kind="otp"), "needs_verification"),
])
def test_typed_errors_map_onto_the_existing_attributes(error, attribute):
    result = LoginResult(**{attribute: True}, error=error)

    assert result.outcome in (BLOCKED, NEED_VERIFICATION)
