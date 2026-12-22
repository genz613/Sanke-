"""Real worker threads with controlled browsers; no accounts or mail are used."""

import threading
from collections import Counter
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from selenium.common.exceptions import WebDriverException

from mail_engine.automation import batch_queue
from tests.integration.test_worker_lock_lifetime import actual_run_pass


@pytest.fixture
def pool(monkeypatch):
    workers, launches, processed = [], [], []
    lock = threading.Lock()
    account_action = lambda driver, row: True

    class Browser:
        def __init__(self, instance_id, **kwargs):
            self.slot = instance_id

        def launch_browser(self):
            with lock:
                launches.append(self.slot)
            return SimpleNamespace(slot=self.slot)

        def close_browser(self):
            pass

    def handler(driver, path):
        def process(row):
            with lock:
                processed.append((driver.slot, row))
            return fixture.action(driver, row)
        return SimpleNamespace(process_account=process, excel=Mock(
            get_sender_by_row=Mock(return_value=('fixture@example.test', '', 'PENDING', 0))))

    def factory(**kwargs):
        worker = batch_queue.MultiBrowserWorker(**kwargs)
        workers.append(worker)
        return worker

    monkeypatch.setattr(batch_queue, 'BrowserManager', Browser)
    monkeypatch.setattr(batch_queue, 'OutlookHandler', handler)
    monkeypatch.setattr(batch_queue, 'time', SimpleNamespace(sleep=lambda _: None))
    monkeypatch.setattr('mail_engine.stats.DatabaseManager', Mock())
    fixture = SimpleNamespace(workers=workers, launches=launches, processed=processed,
                              factory=factory, action=account_action,
                              ledger=SimpleNamespace(failed=threading.Event(), check_ready=lambda: None))
    return fixture


@pytest.mark.parametrize('configured,available', [(8, 8), (3, 8), (8, 2)])
def test_configured_slots_run_concurrently_up_to_eligible_sender_count(pool, configured, available, capsys):
    expected = min(configured, available)
    barrier = threading.Barrier(expected)
    seen = set()
    lock = threading.Lock()
    failures = []

    def action(driver, row):
        with lock:
            first = driver.slot not in seen
            seen.add(driver.slot)
        if first:
            try:
                barrier.wait(5)  # every configured slot must enter before any leaves
            except threading.BrokenBarrierError:
                failures.append(driver.slot)
        return True

    pool.action = action
    actual_run_pass(pool.ledger, pool.factory, configured)(list(range(1, available + 1)))
    assert not failures
    assert seen == set(range(expected))
    assert sorted(row for _, row in pool.processed) == list(range(1, available + 1))
    assert len(pool.workers) == expected and all(not w.is_alive() for w in pool.workers)
    assert f'Browser pool: {expected}/{configured} slots' in capsys.readouterr().out


def test_fast_first_slot_cannot_take_other_slots_initial_accounts_during_stagger(pool):
    def stagger(_):
        # Deterministically let the previous worker drain everything it can
        # before starting the next. Each slot must still get its initial account.
        pool.workers[-1].join(5)
        assert not pool.workers[-1].is_alive()

    actual_run_pass(pool.ledger, pool.factory, 8,
                    clock=SimpleNamespace(sleep=stagger))(list(range(1, 9)))
    assert pool.processed == [(slot, slot + 1) for slot in range(8)]
    assert Counter(pool.launches) == Counter(range(8))


def test_crashed_browser_is_replaced_while_other_slots_continue(pool):
    initial = threading.Barrier(3)
    replacement = threading.Event()
    failures = []

    def action(driver, row):
        if row <= 3:
            try:
                initial.wait(5)
            except threading.BrokenBarrierError:
                failures.append('initial slots did not launch')
            if driver.slot == 0:
                raise WebDriverException('fixture browser was killed')
            if not replacement.wait(5):
                failures.append('failed slot did not relaunch independently')
        else:
            assert driver.slot == 0
            replacement.set()
        return True

    pool.action = action
    actual_run_pass(pool.ledger, pool.factory, 3)([1, 2, 3, 4])
    assert not failures and replacement.is_set()
    assert Counter(pool.launches) == {0: 2, 1: 1, 2: 1}
    assert sorted(pool.processed) == [(0, 1), (0, 4), (1, 2), (2, 3)]
