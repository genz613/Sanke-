"""Offline Firefox boundary checks with real native clicks and temporary SQLite."""

from contextlib import ExitStack
import os
import sqlite3
from urllib.parse import quote
from unittest.mock import Mock

import pytest
from selenium.common.exceptions import WebDriverException
from selenium.webdriver.common.by import By
from selenium.webdriver.remote.webelement import WebElement

from mail_engine.auth.login_utils import LoginUtils
from mail_engine.automation.sender_worker import MailSender
from mail_engine.locators import Locators
from mail_engine.stats.batch_ledger import BatchLedger, LedgerError
from tests.browser.test_compose_reopen_browser import browser
from tests.integration.test_persistent_entities import store
from tests.integration.test_batch_ledger import seed, dispatch, state

pytestmark = pytest.mark.skipif(os.getenv('OUTLOOK_UI_BROWSER_TESTS') != '1', reason='opt-in offline Firefox tests')


def sender_on(browser, ledger, batch_id, markup):
    browser.get('data:text/html;charset=utf-8,' + quote(
        '<script>window.sendCalls=0</script>' + markup))
    sender = MailSender.__new__(MailSender)
    sender._batch_ledger = ledger
    sender._active_batch = batch_id
    sender.driver = browser
    sender._send_attempted = False
    sender._send_not_invoked = False
    sender.utils = LoginUtils(browser)
    sender.loc = Mock()
    sender.loc.get_locators.return_value = [(By.ID, 'send')]
    return sender


@pytest.mark.parametrize('markup', [
    '<p>No Send control</p>',
    '<button id="send" hidden onclick="window.sendCalls++">Send</button>',
    '<button id="send" disabled onclick="window.sendCalls++">Send</button>',
])
def test_proven_no_native_invocation_releases_armed_batch(browser, store, markup):
    sender_id = seed(store, 1)
    with BatchLedger(store.db) as ledger:
        batch = ledger.reserve(sender_id, 1)
        dispatch(ledger, batch)
        sender = sender_on(browser, ledger, batch.id, markup)
        assert sender._click_send(timeout=0) is False
        assert not sender._send_attempted and sender._send_not_invoked
        assert browser.execute_script('return window.sendCalls') == 0
        ledger.record_result(batch.id, False, send_not_invoked=sender._send_not_invoked)
        assert state(store, batch) == 'REJECTED'
        assert store.db.fetch_one('SELECT reason FROM send_batches WHERE id=?', (batch.id,))[0] == 'SEND_NOT_INVOKED'
        assert ledger.reserve(sender_id, 1).recipient_ids == batch.recipient_ids


def test_native_click_sees_committed_marker_and_sets_live_evidence(browser, store, monkeypatch):
    sender_id = seed(store, 1)
    with BatchLedger(store.db) as ledger:
        batch = ledger.reserve(sender_id, 1)
        dispatch(ledger, batch)
        sender = sender_on(browser, ledger, batch.id, '<button id="send" onclick="window.sendCalls++">Send</button>')
        native_click = WebElement.click
        observed = []
        def inspect_then_click(element):
            assert sender._send_attempted and not sender._send_not_invoked
            with sqlite3.connect(store.path) as reader:
                observed.append(reader.execute('SELECT state FROM send_batches WHERE id=?', (batch.id,)).fetchone()[0])
            return native_click(element)
        monkeypatch.setattr(WebElement, 'click', inspect_then_click)
        assert sender._click_send(timeout=0) is True
        assert observed == ['DISPATCH_ARMED']
        assert browser.execute_script('return window.sendCalls') == 1
        ledger.record_result(batch.id, True)
        assert ledger.totals(sender_id)['confirmed_recipients'] == 1


def test_exception_after_real_click_holds_batch(browser, store, monkeypatch):
    sender_id = seed(store, 1)
    with BatchLedger(store.db) as ledger:
        batch = ledger.reserve(sender_id, 1)
        dispatch(ledger, batch)
        sender = sender_on(browser, ledger, batch.id, '<button id="send" onclick="window.sendCalls++">Send</button>')
        native_click = WebElement.click
        def click_then_fail(element):
            native_click(element)
            raise WebDriverException('simulated lost response after native click')
        monkeypatch.setattr(WebElement, 'click', click_then_fail)
        with pytest.raises(WebDriverException):
            sender._click_send(timeout=0)
        assert sender._send_attempted and not sender._send_not_invoked
        assert browser.execute_script('return window.sendCalls') == 1
        ledger.record_result(batch.id, False, send_not_invoked=sender._send_not_invoked)
        assert state(store, batch) == 'UNCONFIRMED'
        assert ledger.reserve(sender_id, 1) is None


def test_run_stop_prevents_native_click_even_after_arming(browser, store):
    sender_id = seed(store, 1)
    with pytest.raises(LedgerError):
        with BatchLedger(store.db) as ledger:
            batch = ledger.reserve(sender_id, 1)
            dispatch(ledger, batch)
            sender = sender_on(browser, ledger, batch.id, '<button id="send" onclick="window.sendCalls++">Send</button>')
            ledger.failed.set()
            with pytest.raises(LedgerError):
                sender._click_send(timeout=0)
            assert browser.execute_script('return window.sendCalls') == 0
            assert not sender._send_attempted


MODAL_COMPOSE = '''
  <input aria-label="Subject" id="subject">
  <button id="send" aria-label="Send" onclick="window.sendCalls++;
    document.getElementById(document.getElementById('subject').value ?
      'attachment' : 'missing').hidden=false">Send</button>
  <div role="dialog" id="missing" hidden>Missing subject
    <button id="cancel" onclick="this.parentElement.hidden=true">Don't send</button>
  </div>
  <div role="dialog" id="attachment" hidden>Attachment reminder
    <button id="reminder-send" onclick="window.sendCalls++;
      this.parentElement.hidden=true">Send anyway</button>
  </div>
'''


@pytest.mark.parametrize('missing_subject', [False, True])
@pytest.mark.parametrize('stop_at', ['none', 'after_primary', 'during_reminder_lookup'])
def test_modal_send_uses_same_guard_and_preserves_invocation_evidence(
        browser, store, monkeypatch, missing_subject, stop_at):
    """Real primary/subject-retry/reminder clicks, with the production locators."""
    sender_id = seed(store, 1)
    ledger = BatchLedger(store.db)
    native_calls = []
    native_click = WebElement.click
    with ExitStack() as contexts:
        if stop_at != 'none':
            contexts.enter_context(pytest.raises(LedgerError))
        contexts.enter_context(ledger)
        batch = ledger.reserve(sender_id, 1)
        ledger.prepare(batch.id)  # the boundary must arm it before the first click
        sender = sender_on(browser, ledger, batch.id, MODAL_COMPOSE)
        sender.loc = Locators()
        sender._recovery_enabled = False
        if not missing_subject:
            browser.find_element(By.ID, 'subject').send_keys('Fixture subject')

        def observed_click(element):
            key = element.get_attribute('id')
            if key in {'send', 'reminder-send'}:
                assert sender._send_attempted and not sender._send_not_invoked
                assert sender._active_batch == batch.id
                with sqlite3.connect(store.path) as reader:
                    assert reader.execute('SELECT state FROM send_batches WHERE id=?',
                                          (batch.id,)).fetchone()[0] == 'DISPATCH_ARMED'
                native_calls.append(key)
            result = native_click(element)
            expected_primary_count = 2 if missing_subject else 1
            if (stop_at == 'after_primary' and key == 'send'
                    and native_calls.count('send') == expected_primary_count):
                ledger.failed.set()
            return result

        monkeypatch.setattr(WebElement, 'click', observed_click)
        candidates = sender.utils._candidates

        def stop_during_reminder_lookup(*args, **kwargs):
            for element in candidates(*args, **kwargs):
                if (stop_at == 'during_reminder_lookup'
                        and element.get_attribute('id') == 'reminder-send'):
                    ledger.failed.set()  # after arm/readiness, just before native callback
                yield element

        monkeypatch.setattr(sender.utils, '_candidates', stop_during_reminder_lookup)
        assert sender._click_send(timeout=0) is True
        assert sender._send_attempted and not sender._send_not_invoked
        if missing_subject:
            assert sender._handle_missing_subject('Fixture subject') is True
            send_modal = sender._retry_send_after_missing_subject
        else:
            send_modal = sender._handle_attachment_reminder

        if stop_at != 'none':
            with pytest.raises(LedgerError):
                send_modal()
        else:
            assert send_modal() is True

        expected = ['send'] * (2 if missing_subject else 1)
        if stop_at == 'none':
            expected.append('reminder-send')
        assert native_calls == expected
        assert browser.execute_script('return window.sendCalls') == len(expected)
        assert sender._send_attempted and not sender._send_not_invoked
        assert sender._active_batch == batch.id
        assert store.db.fetch_one('SELECT count(*) FROM send_batches')[0] == 1
        if stop_at != 'none':
            # Propagate through the ledger context, too; never clear the stop.
            with pytest.raises(LedgerError):
                ledger.check_ready()
        else:
            ledger.record_result(batch.id, True)
            assert ledger.totals(sender_id)['confirmed_recipients'] == 1


def test_absent_reminder_control_cannot_erase_prior_native_invocation(browser, store):
    sender_id = seed(store, 1)
    with BatchLedger(store.db) as ledger:
        batch = ledger.reserve(sender_id, 1)
        ledger.prepare(batch.id)
        sender = sender_on(browser, ledger, batch.id, MODAL_COMPOSE)
        sender.loc = Locators()
        browser.find_element(By.ID, 'subject').send_keys('Fixture subject')
        assert sender._click_send(timeout=0) is True
        browser.execute_script("document.getElementById('reminder-send').remove()")
        assert sender._handle_attachment_reminder() is False
        assert sender._send_attempted and not sender._send_not_invoked
        assert browser.execute_script('return window.sendCalls') == 1
        ledger.record_result(batch.id, False, send_not_invoked=sender._send_not_invoked)
        assert state(store, batch) == 'UNCONFIRMED'
