"""Offline Firefox DOM fixtures. Opt in with OUTLOOK_UI_BROWSER_TESTS=1.

These pages are synthetic interface variants, not captured Outlook account DOM.
No credentials, recipient files, network pages or actual Send action are used.
"""

import os
from pathlib import Path
from urllib.parse import quote

import pytest
from selenium import webdriver
from selenium.webdriver.firefox.options import Options
from selenium.webdriver.firefox.service import Service

from mail_engine.auth.login_utils import LoginUtils
from mail_engine.auth.login_checker import Login
from mail_engine.locators import Locators

pytestmark = pytest.mark.skipif(os.getenv("OUTLOOK_UI_BROWSER_TESTS") != "1", reason="opt-in offline Firefox tests")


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


@pytest.mark.parametrize("heading", ["Couldn't send this message:", "Couldn’t send this message:"])
@pytest.mark.parametrize("reason,expected", [
    ("You have reached your daily limit. Please try again tomorrow.", "LIMIT_REACHED"),
    ("Your storage is full.", "SEND_UNCONFIRMED"),
])
def test_send_failure_card_opens_scoped_details(browser, monkeypatch, heading, reason, expected):
    from mail_engine.automation import sender_worker
    from mail_engine.automation.sender_worker import MailSender

    utils, loc = page(browser, f'''
      <button id="unrelated" onclick="this.dataset.clicked='yes'">More details</button>
      <section id="toast"><span>{heading}</span><p>Example subject</p>
        <button id="close" onclick="this.parentElement.remove()">X</button>
        <a id="details" href="#" onclick="this.dataset.clicked='yes'; setTimeout(() => {{
          document.getElementById('reason').hidden=false;
        }}, 100); return false;">More details</a>
      </section>
      <div id="reason" role="alertdialog" hidden>{reason}</div>''')
    sender = MailSender.__new__(MailSender)
    sender.utils, sender.loc = utils, loc
    monkeypatch.setattr(sender_worker, "UI_SEND_ERROR_DETAILS_TIMEOUT", 0.5)
    assert sender._inspect_send_failure() == expected
    assert browser.find_element("id", "details").get_attribute("data-clicked") == "yes"
    assert browser.find_element("id", "unrelated").get_attribute("data-clicked") is None
    assert browser.find_element("id", "toast").is_displayed()


def test_explicit_limit_status_detected_without_details(browser):
    from mail_engine.automation.sender_worker import MailSender

    utils, loc = page(browser, '<div role="status">Too many messages have been sent.</div>')
    sender = MailSender.__new__(MailSender)
    sender.utils, sender.loc = utils, loc
    assert sender._inspect_send_failure() == "LIMIT_REACHED"


def test_quoted_failure_card_in_body_is_not_a_notification(browser):
    utils, loc = page(browser, '''<div contenteditable="true" aria-label="Message body">
      <section><span>Couldn't send this message:</span><a>More details</a></section>
    </div>''')
    assert utils.safe_find_any(loc.get_locators("SEND_ERROR"), 0, True) is None


def test_scoped_picker_cancel_preserves_compose_and_other_dialog(browser):
    utils, loc = page(browser, '''
      <div role="dialog"><h2>Unsaved changes</h2><button onclick="this.dataset.clicked='yes'">Cancel</button></div>
      <div role="dialog"><h2>Add recipients</h2><button onclick="this.parentElement.remove()">Cancel</button></div>
      <div contenteditable="true" role="textbox" aria-label="Message body">Keep this draft</div>''')
    assert utils.dismiss_known_overlays(loc)
    assert utils.safe_find_any(loc.get_locators("ADD_RECIPIENTS_MODAL"), 0, True) is None
    assert utils.safe_find_any(loc.get_locators("BODY_FIELD"), 0, True).text == "Keep this draft"
    assert browser.find_element("tag name", "button").get_attribute("data-clicked") is None


def test_stubborn_popup_does_not_report_dismissal(browser):
    utils, loc = page(browser, '<div role="dialog"><h2>Add recipients</h2><button>Cancel</button></div>')
    assert not utils.dismiss_known_overlays(loc, timeout=0.1)


def test_download_card_close_preserves_unrelated_close_button(browser):
    utils, loc = page(browser, '''
      <button aria-label="Close" onclick="this.remove()">Unrelated</button>
      <div role="dialog"><h2>Download the free app</h2>
      <button aria-label="Close" onclick="this.parentElement.remove()">X</button></div>''')
    assert utils.dismiss_known_overlays(loc)
    assert browser.find_element("tag name", "button").text == "Unrelated"


def test_optional_ad_region_and_unknown_verification(browser):
    utils, loc = page(browser, '''
      <aside aria-label="Advertisement"><button aria-label="Close" onclick="this.parentElement.remove()">X</button></aside>
      <div role="dialog"><h2>Verify your identity</h2><button>Cancel</button></div>''')
    assert utils.dismiss_known_overlays(loc)
    assert browser.find_element("css selector", "[role=dialog]").is_displayed()


def test_variants_hidden_duplicates_and_send_later(browser):
    utils, loc = page(browser, '''
      <input aria-label="Bcc" style="display:none">
      <input aria-label="Bcc recipients" id="bcc">
      <input name="subjectbox" id="subject">
      <div contenteditable="true" role="textbox" aria-label="message body" id="body"></div>
      <button aria-label="Send later" id="later">Send later</button>
      <button aria-label="Send (Ctrl+Enter)" id="send">Send</button>''')
    for key, expected in [("BCC_FIELD", "bcc"), ("SUBJECT_FIELD", "subject"),
                          ("BODY_FIELD", "body"), ("SEND_BUTTON", "send")]:
        assert utils.safe_find_any(loc.get_locators(key), 0, True).get_attribute("id") == expected


def test_bcc_toggle_does_not_select_recipient_picker_label(browser):
    utils, loc = page(browser, '''
      <div aria-label="Bcc"><button>Bcc</button><input aria-label="Bcc"></div>
      <button aria-label="Bcc recipients">Bcc</button>
      <button aria-label="Show Bcc" id="toggle">Bcc</button>''')
    assert utils.safe_find_any(loc.get_locators("BCC_BUTTON"), 0, True).get_attribute("id") == "toggle"


def test_all_registry_selectors_parse_in_firefox(browser):
    _, loc = page(browser, '<main>No account data</main>')
    for key, entry in loc.locators.items():
        if any(strategy in entry for strategy in ("css", "xpath", "id", "name")):
            for by, value in loc.get_locators(key):
                browser.find_elements(by, value)


def test_optional_whats_new_card_and_send_warning_are_distinct(browser):
    utils, loc = page(browser, '''
      <section><h2>What's new</h2><button aria-label="Dismiss" onclick="this.parentElement.remove()">X</button></section>
      <div role="alertdialog"><h2>Missing subject</h2><button>Send</button><button>Don't send</button></div>''')
    assert utils.dismiss_known_overlays(loc)
    assert utils.safe_find_any(loc.get_locators("SEND_BUTTON"), 0, True) is None
    assert utils.safe_find_any(loc.get_locators("MISSING_SUBJECT_DONT_SEND"), 0, True) is not None


def test_loading_and_delayed_render_are_waited_for(browser):
    utils, loc = page(browser, '''
      <div id="loadingScreen">Loading</div>
      <script>setTimeout(() => {
        document.getElementById('loadingScreen').remove();
        document.body.insertAdjacentHTML('beforeend', '<input aria-label="Bcc recipients" id="late">');
      }, 300);</script>''')
    assert utils.safe_find_any(loc.get_locators("BCC_FIELD"), 2).get_attribute("id") == "late"


def test_native_click_recovers_blocking_promotion(browser):
    utils, loc = page(browser, '''
      <input aria-label="Subject" onclick="this.dataset.clicked='yes'">
      <div role="dialog" style="position:fixed;inset:0;background:white;z-index:10">
        <h2>Download the free app</h2><button aria-label="Close" onclick="this.parentElement.remove()">X</button>
      </div>''')
    assert utils.safe_click_any(loc.get_locators("SUBJECT_FIELD"), timeout=3)
    assert browser.find_element("tag name", "input").get_attribute("data-clicked") == "yes"


def test_regional_continue_card_selects_link_not_title(browser):
    utils, loc = page(browser, '''
      <h1>Sign in</h1>
      <div role="dialog"><h2>Download the free app designed for your phone</h2>
        <a href="#login" onclick="this.dataset.clicked='yes'">Continue to sign in</a>
      </div>''')
    assert utils.safe_find_any(loc.get_locators("SIGN_IN"), 0, True) is None
    assert utils.safe_click_any(loc.get_locators("CONTINUE_TO_SIGN_IN"), 1, True)
    assert browser.find_element("tag name", "a").get_attribute("data-clicked") == "yes"


def test_verify_email_card_chooses_password_and_waits_for_render(browser):
    _, loc = page(browser, '''
      <div><h1>Verify your email</h1><input type="email" aria-label="Email">
        <button onclick="this.dataset.clicked='yes'">Send code</button>
        <a href="#" onclick="event.preventDefault();setTimeout(() => {
          this.parentElement.innerHTML='<h1>Enter your password</h1><input id=passwordEntry type=password>';
        }, 300)">Use your password</a>
      </div>''')
    login = Login(browser)
    assert login._handle_password_selection()
    assert login.utils.safe_find_any(loc.get_locators("PASSWORD_FIELD"), 0, True) is not None
    assert not login.needs_verification


@pytest.mark.parametrize("markup", [
    '<div><h1>Stay signed in?</h1><button id="yes">Yes</button><button>No</button></div>',
    '<form><div id="KmsiDescription">Stay signed in?</div><input id="yes" type="submit" value="Yes"></form>',
])
def test_stay_signed_in_supports_modern_card_and_legacy_form(browser, markup):
    utils, loc = page(browser, '<button id="unrelated">Yes</button>' + markup)
    assert utils.safe_find_any(loc.get_locators("YES_BUTTON"), 0, True).get_attribute("id") == "yes"


def test_next_does_not_select_send_code(browser):
    utils, loc = page(browser, '''
      <button type="submit">Send code</button><button type="submit" id="next"><span>Next</span></button>''')
    assert utils.safe_find_any(loc.get_locators("NEXT_BUTTON"), 0, True).get_attribute("id") == "next"


def test_hidden_challenge_template_is_not_human_verification(browser):
    page(browser, '''
      <h1>Welcome to Microsoft Outlook</h1><a>Sign in</a>
      <div style="display:none"><h1>Prove you're human</h1></div>
      <script type="application/json">{"message": "Prove you are human"}</script>''')
    login = Login(browser)
    assert not login._is_human_verification()
    browser.execute_script("document.querySelector('div').style.display='block'")
    assert login._is_human_verification()


def test_complete_screenshot_login_sequence_offline(browser):
    html = '''
      <main id="card"></main>
      <script>
        function show(stage) {
          document.body.dataset.stage=stage;
          const card=document.getElementById('card');
          if(stage==='email') card.innerHTML=`<form onsubmit="event.preventDefault();show('choice')">
            <h1>Sign in</h1><input id="usernameEntry" type="email"><button type="submit">Next</button></form>`;
          if(stage==='choice') card.innerHTML=`<div><h1>Verify your email</h1><input type="email">
            <button>Send code</button><a href="#" onclick="event.preventDefault();show('password')">Use your password</a></div>`;
          if(stage==='password') card.innerHTML=`<form onsubmit="event.preventDefault();show('stay')">
            <h1>Enter your password</h1><input id="passwordEntry" type="password"><button type="submit">Next</button></form>`;
          if(stage==='stay') card.innerHTML=`<div><h1>Stay signed in?</h1>
            <button onclick="show('mailbox')">Yes</button><button>No</button></div>`;
          if(stage==='mailbox') card.innerHTML='<button aria-label="New mail">New mail</button>';
        }
        show('email');
      </script>'''

    class FixtureDriver:
        """Use real DOM interactions; map navigation to an offline auth fixture."""
        def get(self, _):
            browser.get("data:text/html;charset=utf-8," + quote(html))

        @property
        def current_url(self):
            stage = browser.execute_script("return document.body.dataset.stage")
            if stage == "mailbox":
                return "https://outlook.live.com/mail/"
            return "https://login.microsoftonline.com/common/oauth2/v2.0/authorize"

        def __getattr__(self, name):
            return getattr(browser, name)

    login = Login(FixtureDriver())
    assert login.outlook_login("fixture@example.test", "test-only-password")
    assert browser.execute_script("return document.body.dataset.stage") == "mailbox"
    assert not login.needs_verification
    assert not login.account_blocked


def test_recovery_method_card_clicks_not_now_never_review(browser):
    """The reported blocker: dismiss it without touching the affirmative control."""
    utils, loc = page(browser, '''
      <button id="newmail" aria-label="New mail">New mail</button>
      <div role="dialog">
        <h1>Keep access to your account with a recovery method</h1>
        <p>To keep access to recipient@example.test, make sure you have an up-to-date
           recovery method.</p>
        <button id="review" onclick="this.dataset.clicked='yes'">Review recovery method</button>
        <button id="notnow" onclick="this.parentElement.style.display='none'">Not now</button>
      </div>''')
    assert utils.dismiss_known_overlays(loc)
    assert utils.safe_find_any(loc.get_locators("SECURITY_INFO_PENDING"), 0, True) is None
    # The affirmative control stays in the DOM, and must never have been used.
    assert browser.find_element("id", "review").get_attribute("data-clicked") is None
    # The mailbox underneath is usable again.
    assert utils.safe_find_any(loc.get_locators("NEW_MAIL"), 0, True).get_attribute("id") == "newmail"


def test_recovery_card_without_dialog_role_is_still_dismissed(browser):
    utils, loc = page(browser, '''
      <div id="card">
        <h1>Keep access to your account with a recovery method</h1>
        <button id="review">Review recovery method</button>
        <button id="notnow" onclick="document.getElementById('card').remove()">Not now</button>
      </div>''')
    assert utils.dismiss_known_overlays(loc)
    assert browser.find_elements("id", "card") == []


def test_generic_coach_mark_dismissed_by_looks_good(browser):
    utils, loc = page(browser, '''
      <div role="dialog"><h2>Your new inbox</h2>
        <button id="ok" onclick="this.parentElement.remove()">Looks good</button></div>''')
    assert utils.dismiss_known_overlays(loc)
    assert browser.find_elements("css selector", "[role=dialog]") == []


def test_generic_tier_never_dismisses_protected_flows(browser):
    """Verification, live drafts and send warnings keep their Skip/Not now controls."""
    for markup, marker in [
        ('<div role="dialog"><h2>Verify your identity</h2>'
         '<input autocomplete="one-time-code"><button>Skip</button></div>', "[role=dialog]"),
        ('<div role="dialog"><h2>Discard draft?</h2>'
         '<div contenteditable="true" aria-label="Message body">draft</div>'
         '<button>Not now</button></div>', "[role=dialog]"),
        ('<div role="alertdialog"><h2>Couldn\'t send this message:</h2>'
         '<button>Not now</button></div>', "[role=alertdialog]"),
        ('<div role="dialog"><h2>Stay signed in?</h2>'
         '<button>Not now</button><button>Yes</button></div>', "[role=dialog]"),
    ]:
        utils, loc = page(browser, markup)
        assert not utils.dismiss_known_overlays(loc, timeout=0.3)
        assert browser.find_element("css selector", marker).is_displayed()


def _shortcut_sender(browser, utils, loc):
    from mail_engine.automation.sender_worker import MailSender
    sender = MailSender.__new__(MailSender)
    sender.driver, sender.utils, sender.loc = browser, utils, loc
    return sender


# Outlook opens a new message on "N"; the page below mimics that binding only.
COMPOSE_ON_N = '''
      <script>document.addEventListener('keydown', function (e) {
        if (e.key === 'n' && !document.getElementById('body')) {
          var d = document.createElement('div');
          d.id = 'body'; d.setAttribute('contenteditable', 'true');
          d.setAttribute('role', 'textbox'); d.setAttribute('aria-label', 'Message body');
          document.body.appendChild(d);
        }
      });</script>'''


def test_new_mail_shortcut_opens_compose_when_button_is_absent(browser):
    utils, loc = page(browser, '<main>Mailbox with no New mail button</main>' + COMPOSE_ON_N)
    sender = _shortcut_sender(browser, utils, loc)
    assert utils.safe_find_any(loc.get_locators("NEW_MAIL"), 0, True) is None
    assert sender._open_compose_via_shortcut() is True
    assert utils.safe_find_any(loc.get_locators("BODY_FIELD"), 0, True).get_attribute("id") == "body"


def test_shortcut_refuses_to_type_into_an_existing_draft(browser):
    """A stray "n" must never reach a live editor."""
    utils, loc = page(browser, '''
      <div id="body" contenteditable="true" role="textbox" aria-label="Message body"></div>''')
    sender = _shortcut_sender(browser, utils, loc)
    assert sender._open_compose_via_shortcut() is False
    assert browser.find_element("id", "body").text == ""


def test_shortcut_refuses_while_focus_is_in_a_text_field(browser):
    utils, loc = page(browser, '<input id="search" aria-label="Search">' + COMPOSE_ON_N)
    browser.find_element("id", "search").click()
    sender = _shortcut_sender(browser, utils, loc)
    assert sender._open_compose_via_shortcut() is False
    assert browser.find_elements("id", "body") == []
