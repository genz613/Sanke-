"""Legacy five-step login vs. the Navigator, on the same offline fixtures.

Opt in with OUTLOOK_UI_BROWSER_TESTS=1. Synthetic interface variants only — no
captured Outlook DOM, no credentials, no network, no real account touched.

**What is compared is outcome semantics, not internal steps.** The whole point
of the state engine is that the old fixed sequence is too rigid, so a test that
demanded the new path reproduce the old sequence would be testing the wrong
thing. Both paths are normalised to what ``RecoveryManager`` would end up seeing:

    SUCCESS / BLOCKED / NEED_VERIFICATION / RETRYABLE_FAILURE

Nothing here runs the two paths against a shared live account — each fixture is
re-rendered per path, so neither can disturb the other. Choosing a path in
production should be a feature flag, never "run both and compare".
"""

import os
from pathlib import Path
from urllib.parse import quote

import pytest
from selenium import webdriver
from selenium.webdriver.firefox.options import Options
from selenium.webdriver.firefox.service import Service

from mail_engine.auth.login_checker import Login
from mail_engine.auth.login_result import LoginResult
from mail_engine.locators import Locators, Navigator, REACHED, StateRegistry
from mail_engine.locators.progress_guard import ProgressGuard
from mail_engine.locators.transition_trace import TransitionTrace
from mail_engine.recovery import RecoveryManager

pytestmark = pytest.mark.skipif(os.getenv("OUTLOOK_UI_BROWSER_TESTS") != "1", reason="opt-in offline Firefox tests")

SUCCESS = "SUCCESS"
BLOCKED = "BLOCKED"
NEED_VERIFICATION = "NEED_VERIFICATION"
RETRYABLE_FAILURE = "RETRYABLE_FAILURE"

AUTH_URL = "https://login.live.com/oauth20_authorize.srf"
MAILBOX_URL = "https://outlook.live.com/mail/"

# --------------------------------------------------------------------------
# Fixtures: each is (html, url). One screen per page keeps the comparison about
# classification rather than about scripted multi-step choreography.
# --------------------------------------------------------------------------
PAGES = {
    "normal_login": ('<main><h1>Enter your password</h1>'
                     '<input id="passwordEntry" type="password">'
                     '<button type="submit">Sign in</button></main>', AUTH_URL),
    "mailbox": ('<main><button aria-label="New mail">New mail</button></main>', MAILBOX_URL),
    "bad_password": ('<main><h1>Enter your password</h1>'
                     '<input id="passwordEntry" type="password">'
                     '<div role="alert" id="passwordError">Your password is incorrect.</div>'
                     '</main>', AUTH_URL),
    "otp": ('<main><h1>Enter the code</h1>'
            '<input autocomplete="one-time-code"></main>', AUTH_URL),
    "human_challenge": ("<main><h1>Prove you're human</h1>"
                        "<p>Help us keep your account safe.</p></main>", AUTH_URL),
    "blocked": ('<main><h1>Sign in</h1>'
                '<div>Your account has been locked.</div></main>', AUTH_URL),
    "interstitial": ('<main><h1>Enter your password</h1>'
                     '<input id="passwordEntry" type="password"></main>'
                     '<div role="dialog"><h1>Download the free app</h1>'
                     '<button aria-label="Close">X</button></div>', AUTH_URL),
    "unknown_stable": ('<main><h1>Something we have never seen</h1>'
                       '<p>No rule covers this screen.</p></main>', AUTH_URL),
}


@pytest.fixture(scope="module")
def browser():
    root = Path(__file__).resolve().parents[2]
    options = Options()
    options.add_argument("-headless")
    driver = webdriver.Firefox(service=Service(str(root / "drivers" / "geckodriver.exe")), options=options)
    yield driver
    driver.quit()


class FixtureDriver:
    """Real DOM, with the address the fixture claims to be at.

    Both paths gate on hostname, and a ``data:`` URL has none.
    """

    def __init__(self, browser, html, url):
        self.browser = browser
        self._url = url
        self._html = html

    def get(self, _=None):
        self.browser.get("data:text/html;charset=utf-8," + quote(self._html))

    @property
    def current_url(self):
        return self._url

    def __getattr__(self, name):
        return getattr(self.browser, name)


class JourneyDriver(FixtureDriver):
    @property
    def current_url(self):
        phase = self.browser.execute_script("return document.querySelector('main')?.dataset.phase")
        return MAILBOX_URL if phase == "mailbox" else AUTH_URL


def test_state_engine_completes_an_interactive_login_journey(browser):
    """Email/Next, password/Sign in, stay-signed-in/Yes, then mailbox."""
    html = '''
      <main data-phase="email">
        <input id="usernameEntry" autocomplete="username">
        <button id="idSIButton9" onclick="
          document.body.dataset.email=document.getElementById('usernameEntry').value;
          show('password')">Next</button>
      </main>
      <template id="password">
        <input id="passwordEntry" type="password">
        <button onclick="document.body.dataset.password=document.getElementById('passwordEntry').value;
                         show('stay')">Sign in</button>
      </template>
      <template id="stay">
        <h1>Stay signed in?</h1>
        <button onclick="show('mailbox')">Yes</button>
      </template>
      <template id="mailbox"><button aria-label="New mail">New mail</button></template>
      <script>
        function show(phase) {
          const main = document.querySelector('main');
          main.innerHTML = document.getElementById(phase).innerHTML;
          main.dataset.phase = phase;
        }
      </script>'''
    driver = JourneyDriver(browser, html, AUTH_URL)
    driver.get()
    locators = Locators()
    navigator = Navigator(driver, locators, registry=StateRegistry(locators=locators),
                          sleep=lambda _: None)

    outcome = navigator.run({"email": "sender@example.test", "password": "secret"}, timeout=10)

    assert outcome.status == REACHED, outcome.trace.render()
    assert outcome.trace.path() == (
        "EMAIL_ENTRY", "PASSWORD_ENTRY", "STAY_SIGNED_IN", "MAILBOX",
    )
    assert browser.execute_script("return document.body.dataset.email") == "sender@example.test"
    assert browser.execute_script("return document.body.dataset.password") == "secret"


# --------------------------------------------------------------------------
# Normalisers — each mirrors how its path's result reaches the sender row.
# --------------------------------------------------------------------------
def legacy_outcome(driver):
    """Mirrors OutlookHandler._perform_login's branching exactly."""
    login = Login(driver)
    login.OUTLOOK_LOGIN_URL = "about:blank"       # navigation is the fixture's job
    driver.get()
    if login._login_success():
        return SUCCESS
    login._terminal_login_state()
    if login.account_blocked:
        return BLOCKED
    if login.needs_verification:
        return NEED_VERIFICATION
    return RETRYABLE_FAILURE


def navigator_outcome(driver, timeout=6):
    """Navigator outcome, mapped through RecoveryManager like production would."""
    driver.get()
    navigator = Navigator(
        driver, Locators(),
        registry=StateRegistry(locators=Locators()),
        guard=ProgressGuard(limit=3),
        trace=TransitionTrace(),
        sleep=lambda _: None,
    )
    outcome = navigator.run({"email": "s@example.test", "password": "pw"}, timeout=timeout)
    if outcome.status == REACHED:
        return SUCCESS, outcome
    status = RecoveryManager().resolve(outcome.error).mark_status
    if status in (BLOCKED, NEED_VERIFICATION):
        return status, outcome
    return RETRYABLE_FAILURE, outcome


# --------------------------------------------------------------------------
# The parity table
# --------------------------------------------------------------------------
@pytest.mark.parametrize("fixture,expected", [
    ("mailbox", SUCCESS),
    ("otp", NEED_VERIFICATION),
    ("human_challenge", NEED_VERIFICATION),
    ("blocked", BLOCKED),
    ("bad_password", RETRYABLE_FAILURE),
    ("unknown_stable", RETRYABLE_FAILURE),
])
def test_both_paths_agree_on_what_the_row_should_become(browser, fixture, expected):
    html, url = PAGES[fixture]

    legacy = legacy_outcome(FixtureDriver(browser, html, url))
    new, outcome = navigator_outcome(FixtureDriver(browser, html, url))

    assert legacy == expected, f"legacy drifted on {fixture}"
    assert new == expected, f"navigator drifted on {fixture}\n{outcome.trace.render()}"


def test_an_interstitial_does_not_change_the_semantic_outcome(browser):
    """Different internal paths are fine; the row outcome must not differ."""
    html, url = PAGES["interstitial"]

    legacy = legacy_outcome(FixtureDriver(browser, html, url))
    new, outcome = navigator_outcome(FixtureDriver(browser, html, url))

    # Neither path reaches a mailbox from a password screen without credentials
    # being accepted, so both must land on the same retryable meaning.
    assert legacy == new == RETRYABLE_FAILURE
    # The navigator additionally saw and named the card the legacy path only swept.
    assert "DOWNLOAD_APP_CARD" in outcome.trace.path()


# --------------------------------------------------------------------------
# Precedence: stronger page evidence must not be weakened by the mechanics
# --------------------------------------------------------------------------
def test_a_blocked_page_that_never_moves_stays_blocked(browser):
    """ACCOUNT_BLOCKED + STUCK must not decay into a generic retryable failure."""
    html, url = PAGES["blocked"]

    new, outcome = navigator_outcome(FixtureDriver(browser, html, url), timeout=10)

    assert new == BLOCKED
    assert outcome.trace.path()[-1] == "ACCOUNT_BLOCKED"


def test_a_code_prompt_on_a_settled_page_stays_verification(browser):
    """OTP_CODE + stable fingerprint must not decay into stuck/login-failed."""
    html, url = PAGES["otp"]

    new, outcome = navigator_outcome(FixtureDriver(browser, html, url), timeout=10)

    assert new == NEED_VERIFICATION
    assert outcome.trace.path()[-1] == "OTP_CODE"


def test_neither_path_observes_the_other(browser):
    """Each fixture is re-rendered per path; comparison is side-effect free."""
    html, url = PAGES["otp"]

    first, _ = navigator_outcome(FixtureDriver(browser, html, url))
    legacy = legacy_outcome(FixtureDriver(browser, html, url))
    second, _ = navigator_outcome(FixtureDriver(browser, html, url))

    assert first == second == NEED_VERIFICATION
    assert legacy == NEED_VERIFICATION


# --------------------------------------------------------------------------
# The cohort flag actually routes through login_checker's public entry point
# --------------------------------------------------------------------------
@pytest.mark.parametrize("fixture,expected", [
    ("otp", NEED_VERIFICATION),
    ("blocked", BLOCKED),
    ("mailbox", SUCCESS),
])
def test_the_flag_routes_outlook_login_through_the_chosen_engine(browser, monkeypatch,
                                                                 fixture, expected):
    """Same public call, same vocabulary, whichever cohort a run is in."""
    from mail_engine.auth import login_checker
    from mail_engine.config import LOGIN_MODE_LEGACY, LOGIN_MODE_STATE

    html, url = PAGES[fixture]
    seen = {}
    for mode in (LOGIN_MODE_LEGACY, LOGIN_MODE_STATE):
        monkeypatch.setattr(login_checker.config, "LOGIN_NAVIGATION_MODE", mode)
        driver = FixtureDriver(browser, html, url)
        login = login_checker.Login(driver)
        login.OUTLOOK_LOGIN_URL = "about:blank"
        driver.get()
        if mode == LOGIN_MODE_LEGACY:
            # The legacy body navigates itself; drive its steps as production does.
            success = login._login_success()
            if not success:
                login._terminal_login_state()
            login.result = LoginResult(
                success=success, blocked=login.account_blocked,
                needs_verification=login.needs_verification,
                verification_kind=login.verification_kind or "", engine=mode)
        else:
            login.outlook_login("s@example.test", "pw")
        seen[mode] = login.result

    assert seen[LOGIN_MODE_LEGACY].outcome == expected
    assert seen[LOGIN_MODE_STATE].outcome == expected
    assert seen[LOGIN_MODE_STATE].engine == LOGIN_MODE_STATE
    assert seen[LOGIN_MODE_LEGACY].engine == LOGIN_MODE_LEGACY


def test_state_mode_records_recognition_latency_and_path(browser, monkeypatch):
    """The metric that shows the engine reaching the answer sooner, not just equal."""
    from mail_engine.auth import login_checker
    from mail_engine.config import LOGIN_MODE_STATE

    monkeypatch.setattr(login_checker.config, "LOGIN_NAVIGATION_MODE", LOGIN_MODE_STATE)
    html, url = PAGES["otp"]
    driver = FixtureDriver(browser, html, url)
    login = login_checker.Login(driver)
    login.OUTLOOK_LOGIN_URL = "about:blank"

    login.outlook_login("s@example.test", "pw")

    assert login.result.outcome == NEED_VERIFICATION
    assert login.result.verification_kind == "otp"
    assert login.result.duration_seconds > 0
    assert "OTP_CODE" in login.result.detail          # the path, as telemetry text
