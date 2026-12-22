"""Regression coverage for regional landing pages and slow authentication cards."""

from unittest.mock import Mock

import pytest
from selenium.common.exceptions import NoSuchWindowException, StaleElementReferenceException, TimeoutException

from mail_engine.auth import login_checker
from mail_engine.auth.login_checker import Login


class Clock:
    now = 0

    def monotonic(self):
        return self.now

    def sleep(self, duration):
        self.now += duration


@pytest.fixture
def flow(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(login_checker.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(login_checker.time, "sleep", clock.sleep)
    driver = Mock()
    driver.current_url = "https://www.microsoft.com/en-in/microsoft-365/outlook/log-in"
    driver.current_window_handle = "main"
    driver.window_handles = ["main"]
    login = Login(driver)
    login.loc = Mock()
    login.loc.get_locators.side_effect = lambda key: [("test", key)]
    login.utils = Mock()
    login.utils.safe_find_any.return_value = None
    login.utils.safe_click_any.return_value = False
    login._terminal_login_state = Mock(return_value=False)
    login._login_success = Mock(return_value=False)
    return login, clock


def editable():
    field = Mock()
    field.is_enabled.return_value = True
    field.get_attribute.return_value = None
    return field


def test_initial_form_can_render_after_old_15_second_deadline(flow):
    login, clock = flow
    field = editable()
    login.driver.current_url = "https://login.microsoftonline.com/common/oauth2/v2.0/authorize"
    login.utils.safe_find_any.side_effect = lambda loc, **kw: (
        field if loc[0][1] == "EMAIL_FIELD" and clock.now >= 22 else None
    )
    assert login._ensure_on_login_page()
    assert 22 <= clock.now < 23


def test_follows_sign_in_then_continue_card_on_second_page(flow):
    login, _ = flow
    phase = ["landing"]

    def find(loc, **kwargs):
        return editable() if phase[0] == "email" and loc[0][1] == "EMAIL_FIELD" else None

    def click(loc, **kwargs):
        key = loc[0][1]
        if phase[0] == "landing" and key == "SIGN_IN":
            phase[0] = "download"
            login.driver.current_url = "https://www.microsoft.com/en-in/microsoft-365/outlook/app"
            return True
        if phase[0] == "download" and key == "CONTINUE_TO_SIGN_IN":
            phase[0] = "email"
            login.driver.current_url = "https://login.microsoftonline.com/common/oauth2/v2.0/authorize"
            return True
        return False

    login.utils.safe_find_any.side_effect = find
    login.utils.safe_click_any.side_effect = click
    assert login._ensure_on_login_page()
    assert phase[0] == "email"


def test_navigation_rerender_does_not_abort_initial_wait(flow):
    login, clock = flow
    login.driver.current_url = "https://login.live.com/"
    stale_once = [True]

    def find(loc, **kwargs):
        if loc[0][1] == "EMAIL_FIELD":
            if stale_once[0]:
                stale_once[0] = False
                raise StaleElementReferenceException()
            return editable()
        return None

    login.utils.safe_find_any.side_effect = find
    assert login._ensure_on_login_page()
    assert clock.now > 0


def test_noop_sign_in_retries_are_bounded(flow, monkeypatch):
    login, clock = flow
    monkeypatch.setattr(login_checker, "UI_LOGIN_PAGE_TIMEOUT", 20)
    login.utils.safe_click_any.side_effect = lambda loc, **kw: loc[0][1] == "SIGN_IN"
    login._log_post_login_diagnostics = Mock()
    assert not login._ensure_on_login_page()
    assert clock.now == 20
    assert sum(count for signature, (count, _) in login._login_actions.items() if signature[-1] == "SIGN_IN") == 3
    login._log_post_login_diagnostics.assert_called_once_with("sign-in page")


def test_recovery_email_is_not_detected_as_username(flow, monkeypatch):
    login, _ = flow
    monkeypatch.setattr(login_checker, "UI_LOGIN_PAGE_TIMEOUT", 1)
    login.driver.current_url = "https://login.live.com/oauth20_authorize.srf"
    login.utils.safe_find_any.side_effect = lambda loc, **kw: (
        editable() if loc[0][1] in {"EMAIL_FIELD", "IDENTITY_VERIFICATION"} else None
    )
    login._log_post_login_diagnostics = Mock()
    assert not login._ensure_on_login_page()
    assert login.needs_verification
    login.utils.safe_click_any.assert_not_called()


def real_terminal_check(login):
    """Restore the real _terminal_login_state over the fixture's stub."""
    login._terminal_login_state = Login._terminal_login_state.__get__(login)
    return login


def test_code_prompt_ends_the_stage_on_the_first_poll(flow, monkeypatch):
    """A verification code screen must not cost a whole step timeout.

    Waiting cannot clear the prompt, so the stage used to poll for the full
    UI_LOGIN_STEP_TIMEOUT and only record NEED_VERIFICATION in the expiry
    branch, holding a browser slot for 45s to reach the same answer.
    """
    login, clock = flow
    real_terminal_check(login)
    login._is_human_verification = Mock(return_value=False)
    login._check_account_blocked = Mock(return_value=False)
    login.utils.safe_find_any.side_effect = lambda loc, **kw: (
        editable() if loc[0][1] == "IDENTITY_VERIFICATION" else None
    )
    login._log_post_login_diagnostics = Mock()

    assert not login._wait_for_stage(lambda: False, 45, "password choice")

    assert login.needs_verification
    assert login.verification_kind == "otp"
    assert clock.now == 0  # decided before the first sleep, not after 45s
    login._log_post_login_diagnostics.assert_not_called()  # never reached expiry


def test_code_prompt_with_a_password_route_is_not_terminal(flow):
    """"Verify your email" ships a "Use your password" link on the real card.

    That path still signs in, so ending the stage on the code prompt alone
    would mark a healthy account NEED_VERIFICATION.
    """
    login, _ = flow
    real_terminal_check(login)
    login._is_human_verification = Mock(return_value=False)
    login._check_account_blocked = Mock(return_value=False)
    login.utils.safe_find_any.side_effect = lambda loc, **kw: (
        editable() if loc[0][1] in {"IDENTITY_VERIFICATION", "USE_PASSWORD"} else None
    )

    assert not login._terminal_login_state()
    assert not login.needs_verification
    assert login.verification_kind is None


def test_human_challenge_is_recorded_separately_from_a_code_prompt(flow):
    login, _ = flow
    real_terminal_check(login)
    login._is_human_verification = Mock(return_value=True)

    assert login._terminal_login_state()
    assert login.needs_verification
    assert login.verification_kind == "human"


def test_ordinary_sign_in_page_is_not_a_terminal_state(flow):
    login, _ = flow
    real_terminal_check(login)
    login._is_human_verification = Mock(return_value=False)
    login._check_account_blocked = Mock(return_value=False)
    login.utils.safe_find_any.return_value = None

    assert not login._terminal_login_state()
    assert not login.needs_verification
    assert login.verification_kind is None


def test_password_choice_waits_for_delayed_card_without_clicking_back(flow):
    login, clock = flow
    switched = []

    def find(loc, **kwargs):
        key = loc[0][1]
        if key == "PASSWORD_FIELD" and switched and clock.now >= switched[0] + 5:
            return editable()
        if key == "USE_PASSWORD" and clock.now >= 18 and not switched:
            return editable()
        return None

    def click(loc, **kwargs):
        if loc[0][1] == "USE_PASSWORD":
            switched.append(clock.now)
            return True
        return False

    login.utils.safe_find_any.side_effect = find
    login.utils.safe_click_any.side_effect = click
    assert login._handle_password_selection()
    assert 23 <= clock.now < 24
    assert all(call.args[0][0][1] != "BACK_BUTTON" for call in login.utils.safe_click_any.call_args_list)


def test_new_regional_tab_then_auth_redirect(flow):
    login, _ = flow
    driver = login.driver
    driver.window_handles = ["main", "new"]
    urls = {"main": driver.current_url, "new": "https://www.microsoft.com/en-in/microsoft-365/outlook/log-in"}

    def switch(handle):
        driver.current_window_handle = handle
        driver.current_url = urls[handle]

    driver.switch_to.window.side_effect = switch
    assert login._switch_to_sign_in_window({"main"})
    assert driver.current_window_handle == "new"
    urls["new"] = "https://login.microsoftonline.com/common/oauth2/v2.0/authorize"
    switch("new")
    login._switch_to_sign_in_window({"main"})
    assert driver.current_window_handle == "new"


def test_closed_source_tab_recovers_before_waiting_again(flow):
    login, clock = flow
    login._terminal_login_state.side_effect = [NoSuchWindowException(), False]
    login._switch_to_sign_in_window = Mock()
    assert login._wait_for_stage(lambda: True, 2, "sign-in page")
    login._switch_to_sign_in_window.assert_called_once()
    assert clock.now > 0


def test_post_login_waits_for_delayed_yes_card_then_mailbox(flow):
    login, clock = flow
    accepted = []
    login._login_success.side_effect = lambda: bool(accepted) and clock.now >= accepted[0] + 8

    def click(loc, **kwargs):
        if loc[0][1] == "YES_BUTTON" and clock.now >= 20 and not accepted:
            accepted.append(clock.now)
            return True
        return False

    login.utils.safe_click_any.side_effect = click
    assert login._handle_post_login("unused@example.test", "unused")
    assert 28 <= clock.now < 29


def test_page_load_timeout_still_inspects_rendered_form(flow):
    login, _ = flow
    login.driver.get.side_effect = TimeoutException()
    login._ensure_on_login_page = Mock(return_value=True)
    for name in ("_enter_email", "_click_next", "_handle_password_selection", "_enter_password",
                 "_submit_password", "_handle_post_login"):
        setattr(login, name, Mock(return_value=True))
    assert login.outlook_login("unused@example.test", "unused")
    login._ensure_on_login_page.assert_called_once()


def test_connection_reset_is_not_reported_as_missing_element(flow, capsys):
    login, _ = flow
    login.driver.get.side_effect = ConnectionResetError(10054, "connection reset")
    login._log_post_login_diagnostics = Mock()
    assert not login.outlook_login("unused@example.test", "unused")
    assert "connection failure: ConnectionResetError" in capsys.readouterr().out
    login._log_post_login_diagnostics.assert_called_once_with("browser connection")
