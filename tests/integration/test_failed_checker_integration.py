"""Failed Checker wired into the real production paths.

Drives the actual MultiBrowserWorker / OutlookHandler / MailSender code with
controlled (mock) browsers and temp SQLite — no Outlook, no network, no real
credentials, recipients or mail. The suite-wide ``failed_dir`` fixture
(tests/conftest.py) points the default checker at a per-test temp directory.
"""

import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from mail_engine.automation import batch_queue, campaign_manager, sender_worker
from mail_engine.automation.sender_worker import MailSender
from mail_engine.config import config
from mail_engine.failed_checker import checker as checker_mod
from mail_engine.locators import Locators
from tests.integration.test_batch_ledger import seed
from tests.integration.test_persistent_entities import store            # noqa: F401  (fixture)
from tests.integration.test_sender_worker_claims import (               # noqa: F401  (fixtures/helpers)
    activated, controlled, run_thread, worker,
)
from tests.unit.test_failed_checker import FakeDriver

from mail_engine.stats.batch_ledger import BatchLedger


def folders(root):
    return sorted(p for p in root.iterdir() if p.is_dir()) if root.exists() else []


def link(folder):
    return (folder / "link.txt").read_text(encoding="utf-8")


def run_claimed(store, controlled, **setup):          # noqa: F811
    sender = seed(store, 4)
    with BatchLedger(store.db) as ledger:
        activated(store, ledger, sender, target=2)
        run_thread(worker([sender]))
        return [tuple(r) for r in store.db.fetch_all(
            "SELECT state, outcome FROM sender_attempts ORDER BY id")]


# ---------------------------------------------------------------------------
# claimed path (_run_claimed_accounts) + OutlookHandler
# ---------------------------------------------------------------------------
def test_normal_success_and_shutdown_capture_nothing(store, controlled, failed_dir):   # noqa: F811
    run_claimed(store, controlled)
    assert controlled.closed == 1
    assert folders(failed_dir) == []


def test_driverless_launch_is_captured_before_cleanup(store, controlled, failed_dir):  # noqa: F811
    controlled.launch_failure = "no-driver"
    seen_at_close = []
    controlled.close_hook = lambda: seen_at_close.append(len(folders(failed_dir)))
    run_claimed(store, controlled)
    (folder,) = folders(failed_dir)
    assert "failure_classification: DRIVER_UNAVAILABLE" in link(folder)
    assert "automation_stage: browser_launch" in link(folder)
    assert controlled.closed == 1 and seen_at_close == [1]        # captured first, then cleanup ran


def test_launch_exception_is_captured_with_source_location(store, controlled, failed_dir):  # noqa: F811
    controlled.launch_failure = "launch"
    run_claimed(store, controlled)
    (folder,) = folders(failed_dir)
    text = link(folder)
    assert "exception_type: RuntimeError" in text and "controlled launch failure" in text
    assert "source_file: tests/integration/test_sender_worker_claims.py" in text
    assert controlled.closed == 1


def test_generic_login_failure_is_captured_in_full(store, controlled, failed_dir):    # noqa: F811
    controlled.login_result = False
    run_claimed(store, controlled)
    (folder,) = folders(failed_dir)
    text = link(folder)
    assert "failure_classification: LOGIN_FAILED" in text and "automation_stage: login" in text
    assert (folder / "metadata.html").exists() and "withheld" not in text


@pytest.mark.parametrize("flag,expected", [("blocked", "ACCOUNT_BLOCKED"),
                                           ("verification", "NEEDS_VERIFICATION")])
def test_provider_restriction_records_classification_only(store, controlled, failed_dir, flag, expected):  # noqa: F811
    setattr(controlled, flag, True)
    controlled.login_result = False
    run_claimed(store, controlled)
    (folder,) = folders(failed_dir)
    text = link(folder)
    assert f"failure_classification: {expected}" in text
    assert "page_url: withheld" in text and "page_title: withheld" in text
    assert not (folder / "screenshot.png").exists()
    assert "omitted: provider restriction/verification screen" in text
    html = (folder / "metadata.html").read_text(encoding="utf-8")
    assert "withheld: provider restriction/verification screen" in html and "sanitized-dom" not in html


def test_login_exception_in_perform_login_is_captured(store, controlled, failed_dir, monkeypatch):    # noqa: F811
    class Exploding:
        def __init__(self, driver): pass
        def outlook_login(self, email, password):
            raise ValueError("login blew up for person@example.test")
    monkeypatch.setattr(campaign_manager, "Login", Exploding)
    run_claimed(store, controlled)
    (folder,) = folders(failed_dir)
    text = link(folder)
    assert "exception_type: ValueError" in text and "failed_operation: _perform_login" in text
    assert "person@example.test" not in text
    assert controlled.closed == 1


def test_send_exception_in_perform_email_sending_is_captured(store, controlled, failed_dir, monkeypatch):  # noqa: F811
    monkeypatch.setattr(sender_worker.MailSender, "send_process",
                        Mock(side_effect=RuntimeError("send pipeline broke")))
    run_claimed(store, controlled)
    (folder,) = folders(failed_dir)
    assert "failed_operation: _perform_email_sending" in link(folder)
    assert "exception_description: send pipeline broke" in link(folder)


def test_process_account_crash_is_captured_and_deduplicated(store, controlled, failed_dir, monkeypatch):  # noqa: F811
    """Two layers report the same browser: one folder only."""
    real = campaign_manager.OutlookHandler.process_account

    def crash(self, row):
        from mail_engine.failed_checker import capture_failure
        capture_failure(self.driver, stage="login", operation="inner layer")
        raise RuntimeError("outer layer sees the crash")

    monkeypatch.setattr(campaign_manager.OutlookHandler, "process_account", crash)
    run_claimed(store, controlled)
    assert len(folders(failed_dir)) == 1
    assert "failed_operation: inner layer" in link(folders(failed_dir)[0])


def test_unconfirmed_send_abort_is_captured_once(store, controlled, failed_dir):   # noqa: F811
    """An armed batch whose send cannot be confirmed ends the session (existing behaviour)."""
    controlled.compose_result = False
    run_claimed(store, controlled)
    found = [f for f in folders(failed_dir) if "SEND_UNCONFIRMED" in link(f)]
    assert len(found) == 1 and len(folders(failed_dir)) == 1
    assert "failed_operation: send result unconfirmed; mailbox recovery exhausted" in link(found[0])
    assert controlled.closed == 1


def test_checker_failure_never_blocks_cleanup_or_changes_outcomes(store, controlled, failed_dir, monkeypatch):  # noqa: F811
    controlled.launch_failure = "no-driver"
    healthy = run_claimed(store, controlled)

    monkeypatch.setattr(checker_mod.FailedChecker, "_capture",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("checker bug")))
    monkeypatch.setattr(checker_mod, "get_failed_checker",
                        lambda: (_ for _ in ()).throw(RuntimeError("checker unavailable")))
    before = controlled.closed
    broken = run_claimed(store, controlled)
    assert controlled.closed == before + 1                     # cleanup still executed
    assert broken[-len(healthy):] == healthy                   # identical DB outcome with a broken checker


def test_disabled_checker_yields_identical_database_outcomes(store, controlled, failed_dir, monkeypatch):   # noqa: F811
    controlled.login_result = False
    first = run_claimed(store, controlled)
    monkeypatch.setenv("FAILED_CHECKER_DISABLED", "1")
    second = run_claimed(store, controlled)
    assert second[-len(first):] == first
    assert len(folders(failed_dir)) == 1                       # only the enabled run captured


# ---------------------------------------------------------------------------
# legacy path (_run_accounts)
# ---------------------------------------------------------------------------
@pytest.fixture
def legacy(monkeypatch):
    state = SimpleNamespace(launch="ok", process=lambda driver, row: True, closed=0,
                            events=[], managers=[])

    class Browser:
        def __init__(self, **kwargs):
            self.driver = None
            state.managers.append(self)

        def launch_browser(self):
            if state.launch == "raise":
                raise RuntimeError("legacy launch failure")
            self.driver = None if state.launch == "none" else FakeDriver()
            return self.driver

        def close_browser(self):
            state.closed += 1
            state.events.append("close")

    def handler(driver, path):
        return SimpleNamespace(
            process_account=lambda row: state.process(driver, row),
            excel=Mock(get_sender_by_row=Mock(return_value=("s@example.test", "", "PENDING", 0))))

    monkeypatch.setattr(batch_queue, "BrowserManager", Browser)
    monkeypatch.setattr(batch_queue, "OutlookHandler", handler)
    monkeypatch.setattr(batch_queue, "time", SimpleNamespace(sleep=lambda _: None))
    monkeypatch.setattr("mail_engine.stats.DatabaseManager", Mock())
    monkeypatch.setattr(batch_queue.BatchLedger, "_active", None, raising=False)
    return state


def run_legacy(rows=(1,)):
    instance = batch_queue.MultiBrowserWorker("firefox", list(rows), 3)
    instance.run()
    assert instance.finished.is_set() and instance.queue.in_flight() == set()


def test_legacy_normal_run_captures_nothing(legacy, failed_dir):
    run_legacy()
    assert legacy.closed >= 1 and folders(failed_dir) == []


def test_legacy_crash_on_row_is_captured_before_cleanup(legacy, failed_dir):
    legacy.process = lambda driver, row: (_ for _ in ()).throw(KeyError("row exploded"))
    legacy.events.append("start")
    order = []
    original = failed_dir

    real_close = batch_queue.BrowserManager.close_browser
    def spy(self):
        order.append(len(folders(original)))
        real_close(self)
    batch_queue.BrowserManager.close_browser = spy
    try:
        run_legacy()
    finally:
        batch_queue.BrowserManager.close_browser = real_close
    (folder,) = folders(failed_dir)
    text = link(folder)
    assert "exception_type: KeyError" in text and "worker_id: 3" in text
    assert "screenshot_status: saved" in text or "screenshot_status: omitted" in text
    assert order and order[-1] == 1                           # folder existed when cleanup ran


def test_legacy_launch_exception_and_missing_driver_are_captured(legacy, failed_dir):
    legacy.launch = "raise"
    run_legacy()
    legacy.launch = "none"
    run_legacy((2,))
    texts = [link(f) for f in folders(failed_dir)]
    assert any("exception_type: RuntimeError" in t for t in texts)
    assert any("failure_classification: DRIVER_UNAVAILABLE" in t for t in texts)


def test_legacy_checker_failure_does_not_block_cleanup(legacy, failed_dir, monkeypatch):
    monkeypatch.setattr(checker_mod, "get_failed_checker",
                        lambda: (_ for _ in ()).throw(RuntimeError("checker unavailable")))
    legacy.process = lambda driver, row: (_ for _ in ()).throw(KeyError("row exploded"))
    run_legacy()
    assert legacy.closed >= 1


def test_concurrent_workers_capture_separately(legacy, failed_dir):
    legacy.process = lambda driver, row: (_ for _ in ()).throw(KeyError("boom"))
    workers = [batch_queue.MultiBrowserWorker("firefox", [i], i) for i in range(1, 9)]
    threads = [threading.Thread(target=w.run) for w in workers]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    assert len(folders(failed_dir)) == 8
    assert {f"worker_id: {i}" for i in range(1, 9)} == {
        next(l for l in link(f).splitlines() if l.startswith("worker_id")) for f in folders(failed_dir)}


# ---------------------------------------------------------------------------
# MailSender.send_process abort points (real method, controlled collaborators)
# ---------------------------------------------------------------------------
def make_sender(monkeypatch, driver=None):
    s = MailSender.__new__(MailSender)
    s.driver = driver or FakeDriver()
    s.loc = Locators()
    s.utils = Mock()
    s.sender_excel_mgr = Mock()
    s.sender_row = 7
    s.current_email = "s@example.test"
    s.recipient_mgr = Mock()
    s.recipient_mgr.get_batch_recipients_payload.return_value = ("bcc@example.test", [1])
    s.content_mgr = Mock()
    s.to_email_id = ""
    s.sender_session = None
    s._batch_ledger = None
    s._recovery_enabled = False
    s._mailbox_recoveries = 0
    s._handle_unexpected_modal = Mock(return_value=False)
    s._update_recipient_status = Mock()
    for name, value in dict(EMAILS_PER_ACCOUNT_MIN=5, EMAILS_PER_ACCOUNT_MAX=5, BCC_PER_EMAIL_MIN=1,
                            BCC_PER_EMAIL_MAX=1, EMAIL_DELAY_SECONDS=0).items():
        monkeypatch.setattr(config, name, value)
    return s


def test_three_failures_capture_last_unfound_locator_and_exception(monkeypatch, failed_dir):
    s = make_sender(monkeypatch)
    s.loc.get_js_inject_safe = Mock(return_value=None)

    def compose(*args, **kwargs):
        s._js_fallback_find("BCC_FIELD")              # the real "not found" exit
        raise LookupError("no such element for person@example.test")

    s._compose_and_send = compose
    assert s.send_process() == (False, 0)
    (folder,) = folders(failed_dir)
    text = link(folder)
    assert "failure_classification: CONSECUTIVE_SEND_FAILURES" in text
    assert "locator_key: BCC_FIELD" in text and "worker_id: row-7" in text
    assert "exception_type: LookupError" in text and "person@example.test" not in text
    html = (folder / "metadata.html").read_text(encoding="utf-8")
    assert "Failed locator / element probes" in html and "match_count" in html
    for by, value in Locators().get_locators_safe("BCC_FIELD")[:1]:
        import html as h
        assert h.escape(value, quote=True)[:30] in html


def test_dead_driver_abort_is_captured_without_raising(monkeypatch, failed_dir):
    s = make_sender(monkeypatch, driver=FakeDriver(dead=True))
    assert s.send_process() == (False, 0)
    (folder,) = folders(failed_dir)
    assert "failure_classification: DRIVER_DEAD" in link(folder)
    assert "page_url: unavailable" in link(folder)


def test_successful_send_session_captures_nothing(monkeypatch, failed_dir):
    s = make_sender(monkeypatch)
    s._compose_and_send = Mock(return_value=True)
    assert s.send_process() == (True, 5)
    assert folders(failed_dir) == []


def test_daily_limit_is_a_normal_outcome_and_not_captured(monkeypatch, failed_dir):
    s = make_sender(monkeypatch)
    s._compose_and_send = Mock(return_value="LIMIT_REACHED")
    s.send_process()
    assert folders(failed_dir) == []


def test_helper_is_safe_without_locators_or_driver(monkeypatch, failed_dir):
    s = MailSender.__new__(MailSender)            # nothing initialised at all
    s._capture_failed_checker("anything", classification="X")   # must not raise
