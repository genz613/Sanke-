"""Exercise the actual CLI pass with real threads and a temporary campaign lock."""

import ast
import inspect
import signal
import threading
from types import SimpleNamespace

import pytest

from mail_engine import cli
from mail_engine.automation.batch_queue import SenderRowQueue
from mail_engine.stats.batch_ledger import BatchLedger
from mail_engine.stats.database_lock import DatabaseLock
from tests.integration.test_persistent_entities import store
from tests.integration.test_batch_ledger import seed


def assert_locked(path):
    with pytest.raises(RuntimeError, match='already in use'):
        with DatabaseLock(path):
            pytest.fail('Campaign lock released while a worker still owns execution')


def actual_run_pass(ledger, factory, worker_count, clock=None):
    """Isolate the nested pass from interactive CLI/config import, not its logic."""
    tree = ast.parse(inspect.getsource(cli.run_cli))
    node = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == 'run_pass')
    namespace = {
        'ledger': ledger, 'MultiBrowserWorker': factory,
        'SenderRowQueue': SenderRowQueue, 'num_instances': worker_count,
        'config': SimpleNamespace(RETRY_ATTEMPTS=0, STAGGER_DELAY_MIN=0,
                                  STAGGER_DELAY_MAX=0, BROWSER_NAME='firefox'),
        'random': cli.random, 'time': clock or cli.time,
        '_defer_worker_interrupts': cli._defer_worker_interrupts,
        '_start_campaign_worker': cli._start_campaign_worker,
        '_join_campaign_workers': cli._join_campaign_workers,
    }
    exec(compile(ast.Module(body=[node], type_ignores=[]), cli.__file__, 'exec'), namespace)
    return namespace['run_pass']


class ControlledWorker(threading.Thread):
    def __init__(self, mode, path):
        super().__init__(daemon=True)
        self.mode, self.path = mode, path
        self.finished = threading.Event()
        self.entered = threading.Event()
        self.release = threading.Event()
        self.bootstrap_release = threading.Event()
        self.join_calls = 0
        self.timed_out = False

    def _bootstrap_inner(self):
        if self.mode == 'before_ident':
            if not self.bootstrap_release.wait(5):
                self.timed_out = True
        super()._bootstrap_inner()

    def start(self):
        if self.mode == 'before_creation':
            raise RuntimeError('injected failure before OS creation')
        if self.mode == 'before_ident':
            def interrupt_bootstrap_wait(*args, **kwargs):
                assert self._handle.ident  # OS thread exists, Thread.ident does not
                assert self.ident is None
                raise KeyboardInterrupt
            self._started.wait = interrupt_bootstrap_wait
        super().start()
        assert self.entered.wait(5)
        if self.mode == 'after_creation':
            raise KeyboardInterrupt

    def run(self):
        try:
            self.entered.set()
            if not self.release.wait(5):
                self.timed_out = True
        finally:
            self.finished.set()

    def join(self, *args, **kwargs):
        self.join_calls += 1
        assert self.ident is not None, 'Never-started objects must not be joined'
        return super().join(*args, **kwargs)


@pytest.mark.parametrize('modes', [
    ['after_creation'],
    ['before_creation'],
    ['normal', 'normal', 'after_creation'],
    ['normal', 'before_creation'],
])
def test_startup_outcome_retains_lock_until_all_started_workers_exit(store, modes):
    seed(store, 1)
    workers, shutdown_checks = [], []
    expected = RuntimeError if modes[-1] == 'before_creation' else KeyboardInterrupt

    def factory(**kwargs):
        worker = ControlledWorker(modes[len(workers)], store.path)
        workers.append(worker)
        original_wait = worker.finished.wait

        def shutdown_wait(timeout=None):
            assert worker.ident is not None, 'Never-started worker must not be awaited'
            assert worker.is_alive()
            assert_locked(store.path)
            shutdown_checks.append(worker)
            worker.release.set()
            return original_wait(5)

        worker.finished.wait = shutdown_wait
        return worker

    try:
        with pytest.raises(expected):
            with BatchLedger(store.db) as ledger:
                actual_run_pass(ledger, factory, len(modes))(list(range(len(modes))))
        assert ledger.failed.is_set()
        started = [w for w in workers if w.mode != 'before_creation']
        assert shutdown_checks == started
        for worker in workers:
            assert not worker.is_alive() and not worker.timed_out
            assert worker.join_calls == (0 if worker.mode == 'before_creation' else 1)
        with DatabaseLock(store.path):
            pass  # release is allowed only after every started OS thread exits
    finally:
        for worker in workers:
            worker.release.set()
            if worker.ident is not None:
                threading.Thread.join(worker, 5)


@pytest.mark.skipif(not hasattr(threading.Thread(), '_handle'), reason='native handle is Python 3.13+')
def test_interruption_after_os_creation_before_thread_ident_is_published(store, monkeypatch):
    seed(store, 1)
    worker = ControlledWorker('before_ident', store.path)
    observations = []
    original_wait = worker.finished.wait

    def bootstrap_wait(_):
        assert worker._handle.ident and worker.ident is None
        assert_locked(store.path)
        observations.append('OS-created; bootstrap pending; lock held')
        worker.bootstrap_release.set()
        assert worker.entered.wait(5)

    def shutdown_wait(timeout=None):
        assert_locked(store.path)
        worker.release.set()
        return original_wait(5)

    monkeypatch.setattr(cli, 'time', SimpleNamespace(sleep=bootstrap_wait))
    worker.finished.wait = shutdown_wait
    try:
        with pytest.raises(KeyboardInterrupt):
            with BatchLedger(store.db) as ledger:
                actual_run_pass(ledger, lambda **kw: worker, 1)([1])
        assert observations == ['OS-created; bootstrap pending; lock held']
        assert worker.join_calls == 1 and not worker.is_alive() and not worker.timed_out
        with DatabaseLock(store.path):
            pass
    finally:
        worker.bootstrap_release.set()
        worker.release.set()
        if worker.ident is not None:
            threading.Thread.join(worker, 5)


def test_repeated_shutdown_interruptions_keep_lock_until_every_worker_exits(store):
    seed(store, 1)
    workers, interruptions = [], []

    def factory(**kwargs):
        worker = ControlledWorker('after_creation' if workers else 'normal', store.path)
        workers.append(worker)
        original_wait, original_join = worker.finished.wait, worker.join
        wait_count, join_count = 0, 0

        def interrupted_wait(timeout=None):
            nonlocal wait_count
            assert_locked(store.path)
            wait_count += 1
            if wait_count <= 3:
                assert worker.is_alive()
                interruptions.append('wait')
                raise KeyboardInterrupt
            worker.release.set()
            return original_wait(5)

        def interrupted_join(*args, **kwargs):
            nonlocal join_count
            assert_locked(store.path)
            join_count += 1
            if join_count <= 2:
                interruptions.append('join')
                raise KeyboardInterrupt
            return original_join(*args, **kwargs)

        worker.finished.wait, worker.join = interrupted_wait, interrupted_join
        return worker

    try:
        with pytest.raises(KeyboardInterrupt):
            with BatchLedger(store.db) as ledger:
                actual_run_pass(ledger, factory, 2)([1, 2])
        assert interruptions.count('wait') == 6 and interruptions.count('join') == 4
        assert all(not w.is_alive() and not w.timed_out and w.join_calls == 1 for w in workers)
        with DatabaseLock(store.path):
            pass
    finally:
        for worker in workers:
            worker.release.set()
            if worker.ident is not None:
                threading.Thread.join(worker, 5)


def test_ctrl_c_during_start_sets_stop_but_defers_exception_until_ident_is_published():
    ledger = SimpleNamespace(failed=threading.Event())
    previous = signal.getsignal(signal.SIGINT)
    worker = threading.Thread(target=lambda: None)
    original_start = worker.start

    def interrupted_start():
        handler = signal.getsignal(signal.SIGINT)
        handler(signal.SIGINT, None)
        assert ledger.failed.is_set() and worker.ident is None
        original_start()

    worker.start = interrupted_start
    try:
        signal.signal(signal.SIGINT, signal.default_int_handler)
        with pytest.raises(KeyboardInterrupt):
            cli._start_campaign_worker(worker, ledger)
        assert worker.ident is not None
        assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
    finally:
        signal.signal(signal.SIGINT, previous)
        if worker.ident is not None:
            worker.join(5)


def test_repeated_ctrl_c_between_shutdown_waits_cannot_unwind_live_worker_ownership(store):
    seed(store, 1)
    workers, signals = [], []
    previous = signal.getsignal(signal.SIGINT)

    class SignalWorker(ControlledWorker):
        signal_pending = False

        def start(self):
            super().start()
            self.signal_pending = True

        def __getattribute__(self, name):
            # This lookup occurs between loop iterations, outside the wait/join
            # exception handler: ordinary repeated Ctrl+C must be deferred here too.
            if (name == 'finished' and threading.current_thread() is threading.main_thread()
                    and self.signal_pending):
                self.signal_pending = False
                assert self.is_alive()
                for _ in range(3):
                    signal.getsignal(signal.SIGINT)(signal.SIGINT, None)
                    assert ledger.failed.is_set()
                    assert_locked(store.path)
                    signals.append(self)
                self.release.set()
            return super().__getattribute__(name)

    def factory(**kwargs):
        worker = SignalWorker('normal', store.path)
        workers.append(worker)
        return worker

    try:
        signal.signal(signal.SIGINT, signal.default_int_handler)
        with pytest.raises(KeyboardInterrupt):
            with BatchLedger(store.db) as ledger:
                actual_run_pass(ledger, factory, 2)([1, 2])
        assert signals == [workers[0]] * 3 + [workers[1]] * 3
        assert all(not w.is_alive() and not w.timed_out for w in workers)
        assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
        with DatabaseLock(store.path):
            pass
    finally:
        signal.signal(signal.SIGINT, previous)
        for worker in workers:
            worker.release.set()
            if worker.ident is not None:
                threading.Thread.join(worker, 5)


def test_ctrl_c_during_startup_to_shutdown_handoff_still_joins_started_worker(store, monkeypatch):
    seed(store, 1)
    worker = ControlledWorker('normal', store.path)
    original_join = cli._join_campaign_workers
    previous = signal.getsignal(signal.SIGINT)

    def interrupted_handoff(threads, ledger):
        assert threads == [worker] and worker.is_alive()
        # Before the shutdown helper installs its own handler: the pass must
        # already own this interval, or a second interrupt releases the lock.
        for _ in range(3):
            signal.getsignal(signal.SIGINT)(signal.SIGINT, None)
            assert ledger.failed.is_set()
            assert_locked(store.path)
        worker.release.set()
        return original_join(threads, ledger)

    monkeypatch.setattr(cli, '_join_campaign_workers', interrupted_handoff)
    try:
        signal.signal(signal.SIGINT, signal.default_int_handler)
        with pytest.raises(KeyboardInterrupt):
            with BatchLedger(store.db) as ledger:
                actual_run_pass(ledger, lambda **kw: worker, 1)([1])
        assert worker.join_calls == 1 and not worker.is_alive() and not worker.timed_out
        with DatabaseLock(store.path):
            pass
    finally:
        signal.signal(signal.SIGINT, previous)
        worker.release.set()
        if worker.ident is not None:
            threading.Thread.join(worker, 5)
