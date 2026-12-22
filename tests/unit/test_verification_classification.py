"""Verification classification on the legacy login path, with synthetic pages only.

No browser, network or real account is involved: the driver is a mock and the
page is described by which locator keys are "visible". Nothing here may ever
click through a verification screen, so every test also asserts that no click
was attempted.
"""

from unittest.mock import Mock

import pytest

from mail_engine.auth import login_checker
from mail_engine.auth.login_checker import Login
from mail_engine.auth.login_result import NEED_VERIFICATION
from mail_engine.locators import Locators, StateRegistry
from mail_engine.locators.escalation import escalate
from mail_engine.locators.state_resolver import RESOLVED, Resolution
from mail_engine.recovery.exceptions import NeedsVerificationError

SECURITY_INFO_URL = "https://account.live.com/proofs/remind?mkt=EN-US&id=123"


class Clock:
    now = 0

    def monotonic(self):
        return self.now

    def sleep(self, duration):
        self.now += duration


def make_login(monkeypatch, url, visible=()):
    clock = Clock()
    monkeypatch.setattr(login_checker.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(login_checker.time, "sleep", clock.sleep)
    driver = Mock()
    driver.current_url = url
    driver.current_window_handle = "main"
    driver.window_handles = ["main"]
    login = Login(driver)
    login.loc = Mock()
    login.loc.get_locators.side_effect = lambda key: [("test", key)]
    login.utils = Mock()
    login.utils.safe_find_any.side_effect = (
        lambda locators, **kw: Mock(text="") if locators[0][1] in visible else None
    )
    login.utils.safe_click_any.return_value = False
    login._log_post_login_diagnostics = Mock()
    return login, clock


def assert_nothing_was_clicked(login):
    login.utils.safe_click_any.assert_not_called()
    login.driver.find_element.assert_not_called()


# --------------------------------------------------- security-info reminder
def test_security_info_page_is_a_distinct_verification_kind(monkeypatch):
    login, _ = make_login(monkeypatch, SECURITY_INFO_URL)

    assert login._terminal_login_state() is True
    assert login.needs_verification and not login.account_blocked
    assert login.verification_kind == "security_info"
    assert_nothing_was_clicked(login)


def test_security_info_page_is_recognised_by_its_heading_on_any_route(monkeypatch):
    login, _ = make_login(monkeypatch, "https://login.live.com/ppsecure/post.srf",
                          visible={"SECURITY_INFO_REMINDER"})

    assert login._terminal_login_state() is True
    assert login.verification_kind == "security_info"


@pytest.mark.parametrize("url", [
    "https://account.live.com/proofs/other",
    "https://outlook.live.com/mail/0/",
    "https://login.live.com/oauth20_authorize.srf",
])
def test_other_pages_are_not_mistaken_for_the_security_info_page(monkeypatch, url):
    login, _ = make_login(monkeypatch, url)

    assert login._terminal_login_state() is False
    assert not login.needs_verification and login.verification_kind is None


def test_security_info_page_ends_the_stage_at_once_without_confirming_it(monkeypatch):
    login, clock = make_login(monkeypatch, SECURITY_INFO_URL)
    login._ensure_on_login_page = Mock(return_value=True)
    for step in ("_enter_email", "_click_next", "_handle_password_selection", "_submit_password"):
        setattr(login, step, Mock(return_value=True))
    login._enter_password = Mock(return_value=True)

    assert login._login_legacy("synthetic@example.test", "synthetic-secret") is False

    # Terminal on the first poll: no post-login window is spent waiting.
    assert clock.now == 0
    assert login.needs_verification and login.verification_kind == "security_info"
    assert_nothing_was_clicked(login)


def test_outlook_login_reports_security_info_as_need_verification(monkeypatch):
    login, _ = make_login(monkeypatch, SECURITY_INFO_URL)
    login._login_legacy = lambda email, password: (login._terminal_login_state(), False)[1]

    assert login.outlook_login("synthetic@example.test", "synthetic-secret") is False

    assert login.result.outcome == NEED_VERIFICATION
    assert login.result.verification_kind == "security_info"
    assert login.result.as_telemetry()["outcome"] == "NEED_VERIFICATION"


# ------------------------------------------------------------ human and OTP
def test_human_challenge_url_is_human_verification(monkeypatch):
    login, _ = make_login(monkeypatch, "https://account.live.com/Abuse?mkt=EN-US")

    assert login._terminal_login_state() is True
    assert login.needs_verification and login.verification_kind == "human"
    assert_nothing_was_clicked(login)


def test_human_challenge_heading_is_human_verification(monkeypatch):
    login, _ = make_login(monkeypatch, "https://login.live.com/x", visible={"HUMAN_VERIFICATION"})

    assert login._terminal_login_state() is True
    assert login.verification_kind == "human"


def test_code_prompt_with_no_password_route_is_otp(monkeypatch):
    login, _ = make_login(monkeypatch, "https://login.live.com/x", visible={"IDENTITY_VERIFICATION"})

    assert login._terminal_login_state() is True
    assert login.needs_verification and login.verification_kind == "otp"
    assert_nothing_was_clicked(login)


@pytest.mark.parametrize("escape", ["USE_PASSWORD", "PASSWORD_FIELD"])
def test_code_prompt_with_a_password_route_is_not_terminal(monkeypatch, escape):
    login, _ = make_login(monkeypatch, "https://login.live.com/x",
                          visible={"IDENTITY_VERIFICATION", escape})

    assert login._terminal_login_state() is False
    assert not login.needs_verification


def test_stage_timeout_on_a_code_prompt_is_labelled_otp(monkeypatch):
    """A timed-out stage that ends on a code prompt must not lose its kind."""
    login, clock = make_login(monkeypatch, "https://login.live.com/x",
                              visible={"IDENTITY_VERIFICATION", "USE_PASSWORD"})

    assert login._wait_for_stage(lambda: False, 3, "password choice") is False

    assert clock.now >= 3
    assert login.needs_verification
    assert login.verification_kind == "otp"


def test_stage_timeout_keeps_an_already_recorded_kind(monkeypatch):
    login, _ = make_login(monkeypatch, "https://login.live.com/x",
                          visible={"IDENTITY_VERIFICATION", "USE_PASSWORD"})
    login.verification_kind = "human"

    assert login._wait_for_stage(lambda: False, 1, "stage") is False

    assert login.verification_kind == "human"


def test_flags_are_reset_between_attempts(monkeypatch):
    login, _ = make_login(monkeypatch, SECURITY_INFO_URL)
    login._terminal_login_state()
    login._login_legacy = Mock(return_value=True)

    assert login.outlook_login("synthetic@example.test", "synthetic-secret") is True

    assert not login.needs_verification and login.verification_kind is None
    assert login.result.outcome == "SUCCESS"


# ------------------------------------------------------ state-engine parity
def test_state_engine_rule_for_security_info_is_valid_and_escalates_to_verification():
    rules = StateRegistry(locators=Locators()).rules()
    assert rules["SECURITY_INFO_REMINDER"]["act"]["condition"] == "verification"

    error = escalate(Resolution(status=RESOLVED, state="SECURITY_INFO_REMINDER",
                                evidence={"fingerprint": "fp"}),
                     Mock(status="PROGRESSING", detail=""), rules)

    assert isinstance(error, NeedsVerificationError)
    assert error.kind == "security_info"


# ---------------------------------------------- "Almost there" proof selection
# Synthetic pages only. XPath strategies are evaluated with lxml against the
# REAL locators.json; CSS strategies cannot be evaluated offline here.
import lxml.html
from selenium.webdriver.common.by import By

from mail_engine.locators.state_resolver import UNKNOWN, resolve

PROOF_URL = "https://login.live.com/ppsecure/post.srf?username=x"

ALMOST_THERE = (
    "<html><body><main><h1 data-testid='title'>Almost there</h1>"
    "<div role='status'><span data-testid='subtitle'><span>Just one more step to verify it\u2019s you.</span></span></div>"
    "<div role='list'><div role='listitem'><span role='button'>Send a code to a***@example.test</span></div></div>"
    "<span role='button'>Already have a code?</span>"
    "<span role='button'>Don't recognize or have any of these?</span></main></body></html>")
ALMOST_THERE_WITH_PASSWORD = ALMOST_THERE.replace(
    "</main>", "<a href='#' id='idA_PWD_SwitchToPassword'>Use your password</a></main>")
UNRELATED_PAGES = {
    "other 'Almost there' page": "<html><body><h1>Almost there</h1><p>Finish setting up your mailbox.</p></body></html>",
    "password page": "<html><body><h1>Enter password</h1><input type='password' name='passwd'></body></html>",
    "mailbox": "<html><body><div role='main'>Inbox</div></body></html>",
    "'verify' in unrelated copy": "<html><body><p>Please verify your shipping address.</p></body></html>",
}


def xpath_finder(page_html):
    """A stand-in for utils.safe_find_any that runs the real XPath strategies on a synthetic page."""
    doc = lxml.html.fromstring(page_html)

    def safe_find_any(locators, **kwargs):
        for by, value in locators:
            if by == By.XPATH and doc.xpath(value):
                return Mock(text="")
        return None

    return safe_find_any


def real_locator_login(monkeypatch, page_html, url=PROOF_URL):
    login, clock = make_login(monkeypatch, url)
    login.loc = Locators()                                    # the real locators.json
    login.utils.safe_find_any.side_effect = xpath_finder(page_html)
    return login, clock


def test_proof_selection_page_is_identity_verification_on_the_legacy_path(monkeypatch):
    login, _ = real_locator_login(monkeypatch, ALMOST_THERE)

    assert login._terminal_login_state() is True
    assert login.needs_verification and not login.account_blocked
    assert login.verification_kind == "otp"
    assert_nothing_was_clicked(login)


def test_proof_selection_page_ends_login_at_once_and_is_never_completed(monkeypatch):
    login, clock = real_locator_login(monkeypatch, ALMOST_THERE)
    login._ensure_on_login_page = Mock(return_value=True)
    for step in ("_enter_email", "_click_next", "_handle_password_selection",
                 "_enter_password", "_submit_password"):
        setattr(login, step, Mock(return_value=True))

    assert login.outlook_login("synthetic@example.test", "synthetic-secret") is False

    assert clock.now == 0                                     # no 120 s post-login wait
    assert login.result.outcome == NEED_VERIFICATION
    assert login.result.verification_kind == "otp"
    assert_nothing_was_clicked(login)


def test_proof_selection_with_a_password_route_is_left_to_the_existing_escape_hatch(monkeypatch):
    login, _ = real_locator_login(monkeypatch, ALMOST_THERE_WITH_PASSWORD)
    # The synthetic "Use your password" link is a CSS-only (#id) strategy, which
    # lxml cannot evaluate; report it visible the way the live Selenium layer would.
    real_find = login.utils.safe_find_any.side_effect
    login.utils.safe_find_any.side_effect = lambda locators, **kw: (
        Mock(text="") if locators[0][1] == "USE_PASSWORD" else real_find(locators, **kw))

    assert login._terminal_login_state() is False
    assert not login.needs_verification


@pytest.mark.parametrize("name", sorted(UNRELATED_PAGES))
def test_unrelated_pages_are_not_mistaken_for_proof_selection(monkeypatch, name):
    login, _ = real_locator_login(monkeypatch, UNRELATED_PAGES[name], url="https://outlook.live.com/mail/0/")

    assert login._terminal_login_state() is False
    assert not login.needs_verification and login.verification_kind is None


def test_existing_code_prompt_detection_is_unchanged(monkeypatch):
    page = "<html><body><h1>Enter the code</h1><input autocomplete='one-time-code'></body></html>"
    login, _ = real_locator_login(monkeypatch, page, url="https://login.live.com/oauth20_authorize.srf")

    assert login._terminal_login_state() is True
    assert login.verification_kind == "otp"


# ---- state engine. The probe is CSS-only (state_probe.css_probes_for): a locator
# with a CSS strategy that finds nothing is reported ABSENT, not unknown.
def probe_snapshot(page_html, url=PROOF_URL, css_visible=()):
    registry = StateRegistry(locators=Locators())
    text = lxml.html.fromstring(page_html).text_content().lower()
    hits = {name: [p for p in phrases if p.lower() in text]
            for name, phrases in registry.phrase_map().items()}
    visible = {key: key in css_visible for key in registry.css_probe_map(Locators())}
    from urllib.parse import urlparse
    return registry.rules(), {
        "url": url, "host": urlparse(url).hostname, "scope": {"kind": "main", "active": False},
        "text": text[:400], "text_len": len(text), "hits": {k: v for k, v in hits.items() if v},
        "visible": visible, "fingerprint": "synthetic"}


def test_state_engine_resolves_proof_selection_to_the_existing_otp_verification():
    rules, snapshot = probe_snapshot(ALMOST_THERE)

    resolution = resolve(snapshot, rules)
    error = escalate(resolution, Mock(status="PROGRESSING", detail=""), rules)

    assert resolution.status == RESOLVED and resolution.state == "IDENTITY_PROOF_SELECTION"
    assert isinstance(error, NeedsVerificationError) and error.kind == "otp"


def test_state_engine_otp_rule_alone_cannot_see_this_page():
    """Why a dedicated rule exists: IDENTITY_VERIFICATION's CSS probe finds no code input here."""
    rules, snapshot = probe_snapshot(ALMOST_THERE)

    assert snapshot["visible"]["IDENTITY_VERIFICATION"] is False
    assert "OTP_CODE" not in resolve(snapshot, rules).candidates


def test_state_engine_respects_the_password_escape_hatch():
    rules, snapshot = probe_snapshot(ALMOST_THERE_WITH_PASSWORD, css_visible={"USE_PASSWORD"})

    assert resolve(snapshot, rules).state != "IDENTITY_PROOF_SELECTION"


@pytest.mark.parametrize("name", sorted(UNRELATED_PAGES))
def test_state_engine_does_not_fire_on_unrelated_pages(name):
    rules, snapshot = probe_snapshot(UNRELATED_PAGES[name], url="https://login.live.com/x")

    resolution = resolve(snapshot, rules)

    assert resolution.state != "IDENTITY_PROOF_SELECTION"
    error = escalate(resolution, Mock(status="PROGRESSING", detail=""), rules)
    assert not isinstance(error, NeedsVerificationError)


def test_state_engine_rule_is_host_pinned():
    rules, snapshot = probe_snapshot(ALMOST_THERE, url="https://example.test/ppsecure/post.srf")

    assert resolve(snapshot, rules).state != "IDENTITY_PROOF_SELECTION"
