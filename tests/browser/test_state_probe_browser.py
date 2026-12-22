"""StateProbe against real DOM. Opt in with OUTLOOK_UI_BROWSER_TESTS=1.

Synthetic interface variants only — no captured Outlook account DOM, no
credentials, no network. The probe's contract is that it *observes*: it never
decides which state a page is in, so these assert on the evidence it collects,
not on a classification.
"""

import os
from pathlib import Path
from urllib.parse import quote

import pytest
from selenium import webdriver
from selenium.webdriver.firefox.options import Options
from selenium.webdriver.firefox.service import Service

from mail_engine.locators import state_probe

pytestmark = pytest.mark.skipif(os.getenv("OUTLOOK_UI_BROWSER_TESTS") != "1", reason="opt-in offline Firefox tests")

PHRASES = {
    "OTP_CODE": ["enter the code", "verification code", "we sent a code"],
    "PASSWORD_ENTRY": ["password", "forgot password"],
    "DAILY_LIMIT": ["daily limit"],
}


@pytest.fixture(scope="module")
def browser():
    root = Path(__file__).resolve().parents[2]
    options = Options()
    options.add_argument("-headless")
    driver = webdriver.Firefox(service=Service(str(root / "drivers" / "geckodriver.exe")), options=options)
    yield driver
    driver.quit()


def snapshot(browser, html, css_probes=None):
    browser.get("data:text/html;charset=utf-8," + quote(html))
    return state_probe.capture(browser, PHRASES, css_probes)


def test_dialog_text_wins_over_matching_background_text(browser):
    """The modal is what the user is acting on, so the page under it is out of scope."""
    snap = snapshot(browser, '''
      <main><h1>Enter your password</h1><p>Forgot password?</p>
        <input id="passwordEntry" type="password"></main>
      <div role="dialog"><h1>Enter the code</h1>
        <input autocomplete="one-time-code"></div>''')

    assert snap["scope"] == {"kind": "dialog", "active": True}
    assert snap["hits"] == {"OTP_CODE": ["enter the code"]}
    assert "PASSWORD_ENTRY" not in snap["hits"]   # background never scanned


def test_scope_falls_back_through_form_then_main_then_body(browser):
    with_form = snapshot(browser, '<main><p>daily limit</p></main><form><p>Enter the code</p></form>')
    assert with_form["scope"]["kind"] == "form" and with_form["scope"]["active"] is False

    with_main = snapshot(browser, '<main><p>Enter the code</p></main>')
    assert with_main["scope"]["kind"] == "main"

    bare = snapshot(browser, '<p>Enter the code</p>')
    assert bare["scope"]["kind"] == "body"
    assert bare["hits"] == {"OTP_CODE": ["enter the code"]}


def test_matching_is_case_and_whitespace_insensitive(browser):
    snap = snapshot(browser, '<main><h1>ENTER     THE\nCODE</h1></main>')
    assert snap["hits"] == {"OTP_CODE": ["enter the code"]}


def test_several_states_can_match_at_once_and_the_probe_does_not_choose(browser):
    snap = snapshot(browser, '''
      <main><h1>Enter your password</h1><p>Forgot password?</p>
        <p>We sent a code to your inbox</p></main>''')

    assert set(snap["hits"]) == {"OTP_CODE", "PASSWORD_ENTRY"}
    assert snap["hits"]["PASSWORD_ENTRY"] == ["password", "forgot password"]
    assert "state" not in snap and "resolved" not in snap   # observation only


def test_empty_document_yields_a_valid_snapshot_rather_than_raising(browser):
    snap = snapshot(browser, '')

    assert snap["hits"] == {}
    assert snap["text_len"] == 0
    assert snap["scope"]["active"] is False
    assert set(snap) == set(state_probe.EMPTY_SNAPSHOT)


def test_whole_snapshot_costs_one_execute_script(browser, monkeypatch):
    browser.get("data:text/html;charset=utf-8," + quote(
        '<div role="dialog"><h1>Enter the code</h1><input autocomplete="one-time-code"></div>'))

    calls = []
    real = browser.execute_script
    monkeypatch.setattr(browser, "execute_script", lambda *a, **k: (calls.append(a[0]), real(*a, **k))[1])

    snap = state_probe.capture(browser, PHRASES, {"OTP_FIELD": ["input[autocomplete='one-time-code']"]})

    assert len(calls) == 1
    assert snap["visible"] == {"OTP_FIELD": True}


def test_hidden_containers_are_skipped_for_scope_and_for_presence(browser):
    """Outlook leaves dismissed dialogs in the DOM; they must not become scope."""
    snap = snapshot(browser, '''
      <div role="dialog" style="display:none"><h1>Daily limit</h1></div>
      <main><h1>Enter the code</h1>
        <input id="ghost" autocomplete="one-time-code" style="display:none"></main>''',
        css_probes={"OTP_FIELD": ["input[autocomplete='one-time-code']"]})

    assert snap["scope"]["kind"] == "main"          # hidden dialog ignored
    assert "DAILY_LIMIT" not in snap["hits"]
    assert snap["visible"] == {"OTP_FIELD": False}  # hidden input is not present


def test_fingerprint_tracks_content_change_within_one_state(browser):
    """ProgressGuard needs 'same state, page still moving' to differ from 'stuck'."""
    first = snapshot(browser, '<main><h1>Enter the code</h1><p>Sending…</p></main>')
    same = snapshot(browser, '<main><h1>Enter the code</h1><p>Sending…</p></main>')
    moved = snapshot(browser, '<main><h1>Enter the code</h1><p>Code sent</p></main>')

    assert first["fingerprint"] == same["fingerprint"]
    assert first["fingerprint"] != moved["fingerprint"]
    assert first["hits"] == moved["hits"]   # same state, different content


def test_registry_probe_resolver_compose_end_to_end(browser):
    """One seam check: real probe output must satisfy the resolver's contract.

    The resolver's precedence is covered by fast hand-written snapshots; this
    only proves the three pieces still fit together.
    """
    from mail_engine.locators import Locators, StateRegistry, resolve
    from mail_engine.locators import state_probe as probe

    registry = StateRegistry()
    locators = Locators()

    browser.get("data:text/html;charset=utf-8," + quote('''
      <main><h1>Enter your password</h1><input id="passwordEntry" type="password"></main>
      <div role="dialog"><h1>Enter the code</h1>
        <input autocomplete="one-time-code"></div>'''))

    snapshot = probe.capture(
        browser,
        phrases=registry.phrase_map(),
        css_probes=registry.css_probe_map(locators),
    )
    result = resolve(snapshot, registry.rules())

    # data: URLs have no host, so host-pinned rules are correctly filtered out;
    # what matters here is that real output resolves without raising.
    assert snapshot["scope"] == {"kind": "dialog", "active": True}
    assert "OTP_CODE" in snapshot["hits"]
    assert result.status in {"RESOLVED", "UNKNOWN", "AMBIGUOUS"}
    assert "OTP_CODE" in result.rejected or result.state == "OTP_CODE"
