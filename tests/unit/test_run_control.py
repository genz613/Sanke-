"""Pause/resume/stop at safe boundaries. Synthetic data and mocks only; no browser, no mail."""

import threading
import time
from unittest.mock import Mock

import pytest

from mail_engine.automation import batch_queue, sender_worker
from mail_engine.automation.batch_queue import MultiBrowserWorker, SenderRowQueue
from mail_engine.automation.run_control import RunControl, control
from mail_engine.config import config
from tests.unit.test_compose_lifecycle import sender

# The fixtures below patch the shared `time.sleep`; the waits here must stay real.
_real_sleep = time.sleep


@pytest.fixture(autouse=True)
def _idle_control():
    control.reset()
    yield
    control.reset()


def _wait_until(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        _real_sleep(0.01)
    return predicate()


# ------------------------------------------------------------ the switch itself
def test_idle_checkpoint_does_not_block():
    assert RunControl().checkpoint() is True


def test_pause_blocks_until_resume():
    rc = RunControl()
    rc.pause()
    out = []
    t = threading.Thread(target=lambda: out.append(rc.checkpoint(poll=0.01)))
    t.start()
    _real_sleep(0.1)
    assert t.is_alive() and rc.paused
    rc.resume()
    t.join(2)
    assert out == [True] and not rc.paused


def test_stop_wakes_a_paused_waiter_and_reports_stop():
    rc = RunControl()
    rc.pause()
    out = []
    t = threading.Thread(target=lambda: out.append(rc.checkpoint(poll=0.01)))
    t.start()
    rc.stop()
    t.join(2)
    assert out == [False] and rc.stop_requested


def test_pause_after_stop_cannot_undo_the_stop_and_reset_clears_both():
    rc = RunControl()
    rc.stop()
    rc.pause()
    assert rc.checkpoint() is False
    rc.reset()
    assert rc.checkpoint() is True and not rc.paused and not rc.stop_requested


# --------------------------------------------------- between batches (MailSender)
@pytest.fixture
def fast(monkeypatch):
    monkeypatch.setattr(config, "EMAILS_PER_ACCOUNT_MIN", 3)
    monkeypatch.setattr(config, "EMAILS_PER_ACCOUNT_MAX", 3)
    monkeypatch.setattr(config, "EMAIL_DELAY_SECONDS", 0)
    monkeypatch.setattr(sender_worker.time, "sleep", lambda _: None)


def _sender_with_batches():
    s = sender()
    s.recipient_mgr.get_batch_recipients_payload.side_effect = [
        ("a@example.test", [1]), ("b@example.test", [2]), ("c@example.test", [3]),
    ]
    return s


def test_idle_control_leaves_the_loop_unchanged(fast):
    s = _sender_with_batches()
    s._compose_and_send = Mock(return_value=True)
    assert s.send_process() == (True, 3)


def test_stop_ends_between_batches_without_reserving_another(fast):
    s = _sender_with_batches()
    calls = []

    def compose(*a, **k):
        calls.append(1)
        if len(calls) == 2:
            control.stop()  # requested while batch 2 is in flight
        return True

    s._compose_and_send = Mock(side_effect=compose)
    ok, sent = s.send_process()

    assert sent == 2 and s._compose_and_send.call_count == 2
    # The in-flight batch finished and was committed; no third batch was allocated.
    assert s.recipient_mgr.get_batch_recipients_payload.call_count == 2
    from unittest.mock import call
    assert s.recipient_mgr.update_batch_status.call_args_list == [call([1], "USED"), call([2], "USED")]


def test_stop_before_any_send_leaves_the_account_retryable(fast):
    s = _sender_with_batches()
    s._compose_and_send = Mock(return_value=True)
    control.stop()
    assert s.send_process() == (False, 0)
    s.recipient_mgr.get_batch_recipients_payload.assert_not_called()
    s._compose_and_send.assert_not_called()


def test_pause_holds_before_the_next_batch_and_resume_sends_each_once(fast):
    s = _sender_with_batches()
    s._compose_and_send = Mock()

    def compose(*a, **k):
        if s._compose_and_send.call_count == 1:
            control.pause()
        return True

    s._compose_and_send.side_effect = compose
    result = []
    t = threading.Thread(target=lambda: result.append(s.send_process()))
    t.start()

    assert _wait_until(lambda: s._compose_and_send.call_count == 1)
    _real_sleep(0.5)
    assert t.is_alive()                                   # held at the boundary
    assert s._compose_and_send.call_count == 1            # nothing started while paused
    assert s.recipient_mgr.get_batch_recipients_payload.call_count == 1

    control.resume()
    t.join(5)
    assert result == [(True, 3)]
    assert s._compose_and_send.call_count == 3            # no repeats, no skips
    assert s.recipient_mgr.get_batch_recipients_payload.call_count == 3


# ------------------------------------------------------ between accounts (workers)
@pytest.fixture
def worker_env(monkeypatch):
    monkeypatch.setattr(batch_queue.time, "sleep", lambda _: None)
    handlers = []

    def make_handler(driver, path, **kw):
        h = Mock()
        h.process_account.return_value = True
        h.excel.get_sender_by_row.return_value = ("e", "p", "USED", None)
        handlers.append(h)
        return h

    manager = Mock()
    manager.launch_browser.return_value = Mock()
    monkeypatch.setattr(batch_queue, "OutlookHandler", make_handler)
    monkeypatch.setattr(batch_queue, "BrowserManager", Mock(return_value=manager))
    return handlers


def _run_worker(rows):
    q = SenderRowQueue(rows)
    w = MultiBrowserWorker("firefox", q, worker_id=1)
    w.start()
    return q, w


def test_stop_prevents_any_account_from_starting_and_releases_rows(worker_env):
    control.stop()
    q, w = _run_worker([1, 2])
    w.join(5)
    assert not w.is_alive() and worker_env == []
    assert q.in_flight() == set()


def test_pause_holds_accounts_and_resume_processes_each_once(worker_env):
    control.pause()
    q, w = _run_worker([1, 2])
    _real_sleep(0.5)
    assert w.is_alive() and worker_env == []              # no account started while paused
    control.resume()
    w.join(5)
    assert not w.is_alive()
    assert len(worker_env) == 2
    assert [h.process_account.call_args.args[0] for h in worker_env] == [1, 2]
    assert q.in_flight() == set()
