"""Runtime wiring checks with temporary data and mocked browsers; no mail is sent."""

import json
import subprocess
import sys
import threading
from unittest.mock import Mock

import pytest

from mail_engine.automation import batch_queue, proxy_handler, sender_worker
import mail_engine.config as config_loader
from mail_engine.config import AppConfig, FOLDERS_CONFIG, config


@pytest.fixture
def saved_config(tmp_path, monkeypatch):
    monkeypatch.setattr(config_loader.ConfigManager, "_instance", None)
    path = tmp_path / "config.json"
    monkeypatch.setattr(config_loader, "get_config_path", lambda: str(path))
    return path


def test_saved_settings_reach_runtime_without_overriding_schedule(saved_config, monkeypatch):
    saved_config.write_text(json.dumps({
        "to_field": True, "fixed_to_email": "to@example.test", "delay": 0,
        "retry_attempts": 2, "parallel_instances": 4,
        "stagger_delay_min": 7, "stagger_delay_max": 2,
        "bcc_min": 99, "bcc_max": 100, "emails_min": 99, "emails_max": 100,
        "proxy_enabled": True, "proxy_list": ["127.0.0.1:8080"],
    }), encoding="utf-8")
    import mail_engine.config as settings
    runtime = AppConfig()
    monkeypatch.setattr(settings, "config", runtime)
    apply_proxy = Mock()
    monkeypatch.setattr(proxy_handler, "configure", apply_proxy)
    manager = config_loader.ConfigManager()
    manager.sync_to_app_config()
    runtime.set_active_folder("Bingo_2")
    import datetime
    day = datetime.datetime.now().strftime("%A")
    assert (runtime.BCC_PER_EMAIL_MIN, runtime.BCC_PER_EMAIL_MAX) == FOLDERS_CONFIG["Dhruv : Bingo"][day]["bcc"]
    assert (runtime.EMAILS_PER_ACCOUNT_MIN, runtime.EMAILS_PER_ACCOUNT_MAX) == FOLDERS_CONFIG["Dhruv : Bingo"][day]["emails"]
    assert runtime.TO_FIELD and runtime.FIXED_TO_EMAIL == "to@example.test"
    assert runtime.EMAIL_DELAY_SECONDS == 0 and runtime.RETRY_ATTEMPTS == 2
    assert runtime.PARALLEL_INSTANCES == 4
    assert (runtime.STAGGER_DELAY_MIN, runtime.STAGGER_DELAY_MAX) == (2, 7)
    apply_proxy.assert_called_once_with(True, ["127.0.0.1:8080"])
    # Loading settings must not rewrite user files, including legacy keys.
    assert json.loads(saved_config.read_text())["bcc_max"] == 100


def test_proxy_settings_replace_previous_assignments_without_network(monkeypatch):
    monkeypatch.setattr(proxy_handler, "PROXY_LIST", [])
    monkeypatch.setattr(proxy_handler, "USE_PROXIES", False)
    monkeypatch.setattr(proxy_handler, "_PREPARED_SLOT_COUNT", 8)
    monkeypatch.setattr(proxy_handler, "PROXY_SLOT_ASSIGNMENTS", {0: "old:80"})
    monkeypatch.setattr(proxy_handler, "SUCCESSFUL_PROXIES", {"old:80"})
    monkeypatch.setattr(proxy_handler, "FAILED_PROXY_ERRORS", {"bad:80": "timeout"})
    file_loader = Mock(return_value=["file:80"])
    monkeypatch.setattr(proxy_handler, "load_proxies_from_file", file_loader)
    proxy_handler.configure(True, [" new:80 "])
    assert proxy_handler.PROXY_LIST == ["new:80"]
    assert not proxy_handler.PROXY_SLOT_ASSIGNMENTS and not proxy_handler.SUCCESSFUL_PROXIES
    assert not proxy_handler.FAILED_PROXY_ERRORS
    assert proxy_handler._PREPARED_SLOT_COUNT == 0
    file_loader.assert_not_called()
    proxy_handler.configure(False, [])
    file_loader.assert_not_called()
    proxy_handler.configure(True, [])
    assert proxy_handler.PROXY_LIST == ["file:80"]
    file_loader.assert_called_once()


def test_rejected_proxy_is_not_reused_or_replaced_by_direct_connection(monkeypatch):
    from mail_engine.browser.browser_manager import BrowserManager
    monkeypatch.setattr(proxy_handler, "USE_PROXIES", True)
    monkeypatch.setattr(proxy_handler, "USE_AUTHENTICATED_PROXIES", False)
    monkeypatch.setattr(proxy_handler, "PROXY_LIST", ["rejected:80"])
    monkeypatch.setattr(proxy_handler, "PROXY_SLOT_ASSIGNMENTS", {})

    def reject(_):
        proxy_handler.PROXY_SLOT_ASSIGNMENTS[0] = None

    monkeypatch.setattr(proxy_handler, "prepare_proxies_for_instances", reject)
    assert proxy_handler.get_proxy_for_instance(0) is None
    browser = BrowserManager(headless=True)
    with pytest.raises(RuntimeError, match="no usable proxy"):
        browser._get_firefox_options(unique_profile=False)


def test_batch_reports_launch_failure_without_losing_next_account(monkeypatch, capsys):
    browser = Mock()
    browser.launch_browser.side_effect = [RuntimeError("fixture crash"), Mock()]
    monkeypatch.setattr(batch_queue, "BrowserManager", lambda **kw: browser)
    handler = Mock()
    handler.process_account.return_value = True
    handler.excel.get_sender_by_row.return_value = ("sender@example.test", "", "100", 0)
    monkeypatch.setattr(batch_queue, "OutlookHandler", lambda *args: handler)
    monkeypatch.setattr(batch_queue.time, "sleep", lambda _: None)
    import mail_engine.stats as stats
    database = Mock()
    monkeypatch.setattr(stats, "DatabaseManager", lambda: database)
    worker = batch_queue.MultiBrowserWorker("firefox", [1, 2], 1)
    worker.run()
    assert browser.launch_browser.call_count == 2
    handler.process_account.assert_called_once_with(2)
    assert "Failed to launch browser for Row 1" in capsys.readouterr().out
    assert browser.close_browser.call_count == 2
    database.close.assert_called_once_with()


def test_firefox_profile_pins_the_request_language(tmp_path):
    """Every locators.json phrase is English; a localized Outlook breaks them.

    Proxies put slots in other regions, so the request language is pinned in
    the profile rather than left to the exit IP.
    """
    from mail_engine.browser.browser_manager import BrowserManager

    manager = BrowserManager.__new__(BrowserManager)
    manager.incognito = False
    manager._write_firefox_user_prefs(str(tmp_path))

    user_js = (tmp_path / "user.js").read_text(encoding="utf-8")
    assert 'user_pref("intl.accept_languages", "en-US, en");' in user_js
    assert 'user_pref("intl.locale.requested", "en-US");' in user_js


def test_shared_queue_hands_each_row_out_once_then_reports_empty():
    row_queue = batch_queue.SenderRowQueue([1, 2, 3])

    assert row_queue.pending() == [1, 2, 3]
    assert len(row_queue) == 3
    assert [row_queue.next_row() for _ in range(3)] == [1, 2, 3]
    assert row_queue.next_row() is None
    assert row_queue.pending() == []


def test_free_slot_pulls_next_row_while_another_worker_is_still_busy(monkeypatch):
    """A finished browser takes the next sender immediately.

    The old pre-split queues gave each worker a fixed slice, so a slot that
    finished early sat idle until the whole group was done. With one shared
    queue the free slot keeps draining rows while the slow worker is still on
    its first account.
    """
    monkeypatch.setattr(batch_queue, "BrowserManager", lambda **kw: Mock())
    monkeypatch.setattr(batch_queue.time, "sleep", lambda _: None)
    monkeypatch.setattr("mail_engine.stats.DatabaseManager", Mock())

    blocked_on_first_row = threading.Event()
    let_slow_worker_finish = threading.Event()
    processed = {}

    def handler_factory(driver, path):
        handler = Mock()
        handler.excel.get_sender_by_row.return_value = ("s@example.test", "", "PENDING", 0)

        def process_account(row):
            processed.setdefault(threading.current_thread().name, []).append(row)
            if row == 1:
                blocked_on_first_row.set()
                let_slow_worker_finish.wait(5)
            return True

        handler.process_account.side_effect = process_account
        return handler

    monkeypatch.setattr(batch_queue, "OutlookHandler", handler_factory)

    row_queue = batch_queue.SenderRowQueue([1, 2, 3, 4])
    slow = batch_queue.MultiBrowserWorker("firefox", row_queue, 1, proxy_instance_id=0)
    slow.name = "slow"
    slow.start()
    assert blocked_on_first_row.wait(5), "slow worker never started its row"

    fast = batch_queue.MultiBrowserWorker("firefox", row_queue, 2, proxy_instance_id=1)
    fast.name = "fast"
    fast.start()
    fast.join(5)
    assert not fast.is_alive()

    let_slow_worker_finish.set()
    slow.join(5)
    assert not slow.is_alive()

    # The free slot drained the rest instead of waiting for the slow account.
    assert processed["fast"] == [2, 3, 4]
    assert processed["slow"] == [1]
    assert row_queue.pending() == []


def test_saved_email_delay_runs_between_messages_only(monkeypatch):
    monkeypatch.setattr(config, "EMAILS_PER_ACCOUNT_MIN", 2)
    monkeypatch.setattr(config, "EMAILS_PER_ACCOUNT_MAX", 2)
    monkeypatch.setattr(config, "EMAIL_DELAY_SECONDS", 7)
    sleep = Mock()
    monkeypatch.setattr(sender_worker.time, "sleep", sleep)
    sender = sender_worker.MailSender.__new__(sender_worker.MailSender)
    sender._is_driver_alive = Mock(return_value=True)
    sender._safe_action = Mock()
    sender._handle_unexpected_modal = Mock()
    sender.sender_row = 1
    sender.to_email_id = ""
    sender._recovery_enabled = False
    sender.recipient_mgr = Mock()
    sender.recipient_mgr.get_batch_recipients_payload.return_value = ("bcc@example.test", [1])
    sender.content_mgr = Mock()
    sender._compose_and_send = Mock(return_value=True)
    assert sender.send_process() == (True, 2)
    sleep.assert_called_once_with(7)


def test_terminal_hides_routine_logs_but_keeps_errors_and_reports():
    script = """
import logging
from mail_engine.utils.console import configure_console
configure_console()
logging.info('routine status')
logging.getLogger('WDM').info('driver download status')
logging.error('fixture failure')
print('--- Automation Summary (fixture) ---')
print('Recipients used: 25')
"""
    result = subprocess.run([sys.executable, "-X", "utf8", "-c", script],
                            capture_output=True, text=True, encoding="utf-8", check=True)
    assert result.stdout == "--- Automation Summary (fixture) ---\nRecipients used: 25\n"
    assert "fixture failure" in result.stderr
    assert "routine status" not in result.stderr and "driver download status" not in result.stderr


def test_import_cli_without_desktop_or_retired_html_dependencies():
    script = """
import importlib.abc
import sys
class BlockRetiredLibraries(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split('.')[0] in {'PySide6', 'bs4', 'mammoth', 'markdown'}:
            raise AssertionError('retired dependency imported: ' + fullname)
sys.meta_path.insert(0, BlockRetiredLibraries())
import main
import mail_engine.cli
from mail_engine.automation.sender_worker import MailSender
"""
    subprocess.run([sys.executable, "-X", "utf8", "-c", script],
                   capture_output=True, text=True, encoding="utf-8", check=True)


@pytest.mark.parametrize("configured_root", [False, True], ids=["install-workspace", "authorized-root"])
def test_campaign_connects_all_retry_passes_and_preserves_summary(tmp_path, monkeypatch, capsys, configured_root):
    import mail_engine.sender as senders
    import mail_engine.recipient as recipients
    import mail_engine.stats as stats
    import mail_engine.templates as templates
    import mail_engine.config as settings

    # The engine finds campaigns under <install>/workspace, or under the root Automation.exe authorized.
    root = tmp_path / "D" / "BotWorkspace" if configured_root else tmp_path / "workspace"
    (root / "Bingo").mkdir(parents=True)
    runtime = AppConfig()
    runtime.BASE_DIR = str(tmp_path)
    if configured_root:
        runtime.set_workspace_root(root)
    runtime.PARALLEL_INSTANCES = 1
    runtime.RETRY_ATTEMPTS = 2
    monkeypatch.setattr(settings, "config", runtime)
    monkeypatch.setattr(settings, "BASE_DIR", str(tmp_path))
    monkeypatch.setattr(config_loader, "ConfigManager", Mock())
    monkeypatch.setattr(proxy_handler, "USE_PROXIES", False)
    manager = Mock()
    manager.get_available_rows.return_value = [1]
    manager.get_pending_rows.return_value = [1]
    manager.get_deferred_retry_rows.return_value = [1]
    manager.get_sender_by_row.return_value = ("sender@example.test", "", "PENDING", 0)
    for name in ("used", "failed", "blocked", "not_logined", "limit_reached", "need_verification"):
        getattr(manager, f"get_{name}_accounts").return_value = []
    monkeypatch.setattr(senders, "SenderManager", lambda: manager)
    recipient = Mock()
    recipient.get_used_count.return_value = 0
    monkeypatch.setattr(recipients, "RecipientManager", lambda: recipient)
    db = Mock()
    db.return_value.fetch_one.return_value = {"c": 2}
    monkeypatch.setattr(stats, "DatabaseManager", db)
    sync = Mock()
    monkeypatch.setattr(stats, "SyncManager", lambda: sync)
    monkeypatch.setattr(templates, "ContentManager", Mock())
    # This test verifies orchestration only; persistence has dedicated real-DB tests.
    # Retain the unactivated compatibility contract; activated scheduling is
    # exercised separately with real SQLite and the durable queue.
    monkeypatch.setattr('mail_engine.stats.sender_session.active_claim_service', lambda _: None)
    from unittest.mock import MagicMock
    monkeypatch.setattr("mail_engine.stats.batch_ledger.BatchLedger", MagicMock())
    passes = []
    started = []
    joined = []

    class FakeWorker:
        def __init__(self, **kwargs):
            self.options = kwargs
            passes.append(kwargs)

        def start(self):
            started.append(self.options)

        def join(self):
            joined.append(self.options)

    monkeypatch.setattr(batch_queue, "MultiBrowserWorker", FakeWorker)
    from mail_engine.cli import run_cli
    from mail_engine.browser import browser_manager
    from mail_engine.utils import console
    import types
    # Console setup is tested in a subprocess; don't reconfigure pytest capture.
    monkeypatch.setattr(console, "configure_console", lambda: None)
    monkeypatch.setattr(browser_manager, "BrowserManager", Mock())
    win32 = types.ModuleType("win32com")
    win32.client = types.ModuleType("win32com.client")
    win32.client.Dispatch = Mock()
    monkeypatch.setitem(sys.modules, "win32com", win32)
    monkeypatch.setitem(sys.modules, "win32com.client", win32.client)
    run_cli()
    assert len(passes) == 5  # initial + deferred + two configured rounds + final
    assert started == joined == passes
    assert [options.get("is_retry", False) for options in passes] == [False, True, True, True, True]
    # Every worker in a pass shares one queue and pulls rows on demand.
    assert all(options["initial_row"] == 1 for options in passes)
    assert all(options["queue"].in_flight() == {1} for options in passes)
    sync.export_to_excel.assert_called_once()
    manager.Screen_sort_saver.assert_called_once()
    output = capsys.readouterr().out
    # The folder announces itself before any browser opens, and again when done.
    assert "Bingo folder work started" in output
    assert "emails/account" in output and "BCC/email" in output
    assert "--- Automation Summary (Bingo) ---" in output
    assert runtime.DATA_DIR == str(root / "Bingo")
    assert "✅ Used IDs: 0" in output and "❌ Failed IDs: 0" in output
    assert "📊 Total used recipients in Bingo: 0" in output
