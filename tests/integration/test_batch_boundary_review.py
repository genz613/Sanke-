"""Patch 2 review: native invocation evidence, database scope and run ownership."""

from concurrent.futures import ThreadPoolExecutor
import sqlite3
import threading
from unittest.mock import Mock

import pytest
from selenium.common.exceptions import ElementClickInterceptedException, WebDriverException

from mail_engine.auth.login_utils import LoginUtils
from mail_engine.automation.sender_worker import MailSender
from mail_engine.stats.batch_ledger import BatchLedger, LedgerError
from mail_engine.stats.campaigns import ensure_campaign
from tests.integration.test_persistent_entities import store
from tests.integration.test_batch_ledger import seed, dispatch, state


def click_sender(ledger, batch_id, element=None):
    ui = MailSender.__new__(MailSender)
    ui._batch_ledger = ledger
    ui._active_batch = batch_id
    ui._send_attempted = False
    ui._send_not_invoked = False
    ui.loc = Mock()
    ui.utils = LoginUtils(Mock())
    ui.utils._loading = lambda: False
    ui.utils._dismissing_overlay = True
    ui.utils._candidates = lambda *args, **kwargs: iter([] if element is None else [element])
    return ui


@pytest.mark.parametrize('failure', [None, ElementClickInterceptedException, WebDriverException])
def test_invocation_evidence_is_not_inferred_from_helper_boolean(store, failure):
    sender = seed(store, 1)
    with BatchLedger(store.db) as ledger:
        batch = ledger.reserve(sender, 1)
        dispatch(ledger, batch)
        element = None if failure is None else Mock()
        if element is not None:
            element.click.side_effect = failure('native command failed')
        ui = click_sender(ledger, batch.id, element)
        if failure is WebDriverException:
            with pytest.raises(WebDriverException):
                ui._click_send(timeout=0)
        else:
            assert ui._click_send(timeout=0) is False
        assert ui._send_attempted is (element is not None)
        assert ui._send_not_invoked is (element is None)
        ledger.record_result(batch.id, False, send_not_invoked=ui._send_not_invoked)
        assert state(store, batch) == ('REJECTED' if element is None else 'UNCONFIRMED')


def test_missing_button_on_modal_retry_does_not_erase_first_invocation(store):
    sender = seed(store, 1)
    with BatchLedger(store.db) as ledger:
        batch = ledger.reserve(sender, 1)
        dispatch(ledger, batch)
        element = Mock()
        ui = click_sender(ledger, batch.id, element)
        assert ui._click_send(timeout=0) is True
        ui.utils._candidates = lambda *args, **kwargs: iter([])
        assert ui._click_send(timeout=0) is False
        assert ui._send_attempted and not ui._send_not_invoked
        ledger.record_result(batch.id, False, send_not_invoked=ui._send_not_invoked)
        assert state(store, batch) == 'UNCONFIRMED'


def test_failed_no_invocation_finalization_still_recovers_as_uncertain(store):
    sender = seed(store, 1)
    with pytest.raises(LedgerError):
        with BatchLedger(store.db) as ledger:
            batch = ledger.reserve(sender, 1)
            dispatch(ledger, batch)
            ui = click_sender(ledger, batch.id)
            assert ui._click_send(timeout=0) is False
            store.db.execute("""CREATE TRIGGER fail_rejection BEFORE UPDATE ON send_batches
                WHEN NEW.state='REJECTED' BEGIN SELECT RAISE(ABORT,'write failed'); END""")
            ledger.record_result(batch.id, False, send_not_invoked=ui._send_not_invoked)
    store.db.execute('DROP TRIGGER fail_rejection')
    with BatchLedger(store.db) as resumed:
        assert state(store, batch) == 'UNCONFIRMED'
        assert resumed.reserve(sender, 1) is None


def test_another_workers_write_failure_stops_an_already_armed_send(store):
    sender = seed(store, 2)
    lookup_entered, allow_lookup = threading.Event(), threading.Event()
    with pytest.raises(LedgerError):
        with BatchLedger(store.db) as ledger:
            waiting = ledger.reserve(sender, 1)
            dispatch(ledger, waiting)
            failing = ledger.reserve(sender, 1)
            dispatch(ledger, failing)
            element = Mock()
            ui = click_sender(ledger, waiting.id, element)

            def candidates(*args, **kwargs):
                lookup_entered.set()
                assert allow_lookup.wait(5)
                yield element

            ui.utils._candidates = candidates
            store.db.execute("""CREATE TRIGGER stop_confirm BEFORE UPDATE ON send_batches
                WHEN NEW.state='CONFIRMED' BEGIN SELECT RAISE(ABORT,'ledger failure'); END""")
            with ThreadPoolExecutor(max_workers=2) as pool:
                waiting_click = pool.submit(ui._click_send, 0)
                try:
                    assert lookup_entered.wait(5)
                    failing_write = pool.submit(ledger.record_result, failing.id, True)
                    with pytest.raises(LedgerError):
                        failing_write.result(timeout=5)
                    assert ledger.failed.is_set()
                finally:
                    allow_lookup.set()
                with pytest.raises(LedgerError):
                    waiting_click.result(timeout=5)
            element.click.assert_not_called()
            assert not ui._send_attempted
            with pytest.raises(LedgerError):
                ledger.arm(waiting.id)
    assert state(store, waiting) == 'DISPATCH_ARMED'


def test_sqlite_rejects_cross_campaign_sender_recipient_and_run_on_worker_connections(store):
    sender = seed(store, 1)
    conn = store.db.connection_manager.get_conn()
    other = ensure_campaign(conn, 'other-campaign')
    other_sender = conn.execute("INSERT INTO senders(email,folder,campaign_id) VALUES ('s@example.test','other-campaign',?)",
                                (other,)).lastrowid
    other_recipient = conn.execute("INSERT INTO recipients(email,folder,campaign_id) VALUES ('r0@example.test','other-campaign',?)",
                                   (other,)).lastrowid
    conn.execute("INSERT INTO campaign_cycles(id,campaign_id) VALUES ('other-cycle',?)", (other,))
    conn.execute("INSERT INTO send_runs(id,campaign_id,cycle_id,state) VALUES ('other-run',?,'other-cycle','FINISHED')", (other,))
    barrier = threading.Barrier(3)
    with BatchLedger(store.db) as ledger:
        batch = ledger.reserve(sender, 1)

        def check_constraints():
            connection = store.db.connection_manager.get_conn()
            assert connection.execute('PRAGMA foreign_keys').fetchone()[0] == 1
            barrier.wait(timeout=5)  # three distinct, simultaneously live connections
            invalid = [
                ("UPDATE send_batches SET sender_id=? WHERE id=?", (other_sender, batch.id)),
                ("INSERT INTO send_batch_recipients VALUES (?,?,?,?)", (batch.id, other_recipient, ledger.campaign_id, 'r0@example.test')),
                ("INSERT INTO send_batch_recipients VALUES (?,?,?,?)", (batch.id, other_recipient, other, 'r0@example.test')),
                ("UPDATE send_batches SET run_id='other-run',cycle_id='other-cycle' WHERE id=?", (batch.id,)),
            ]
            for sql, params in invalid:
                with pytest.raises(sqlite3.IntegrityError, match='FOREIGN KEY'):
                    connection.execute(sql, params)
            store.db.close()
            assert store.db.connection_manager.get_conn().execute('PRAGMA foreign_keys').fetchone()[0] == 1

        with ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(lambda _: check_constraints(), range(3)))
        assert conn.execute('PRAGMA foreign_key_check').fetchall() == []


def make_orphans(store, sender):
    with pytest.raises(LedgerError):
        with BatchLedger(store.db) as ledger:
            prepared = ledger.reserve(sender, 1)
            ledger.prepare(prepared.id)
            armed = ledger.reserve(sender, 1)
            dispatch(ledger, armed)
            ledger.failed.set()  # leave persisted stages, as an interrupted run does
    return prepared, armed


def test_startup_cannot_allocate_or_publish_run_until_recovery_commits(store, monkeypatch):
    sender = seed(store, 2)
    prepared, armed = make_orphans(store, sender)
    restarted = BatchLedger(store.db)
    recover = restarted._recover
    checks = []

    def gated_recovery(conn, run_id=None):
        if run_id is not None:
            return recover(conn, run_id)
        for phase in ('before_recovery', 'after_recovery_before_commit'):
            if phase == 'after_recovery_before_commit':
                recover(conn)
            assert not restarted.running and BatchLedger._active is None
            with pytest.raises(LedgerError):
                restarted.reserve(sender, 1)
            with pytest.raises(LedgerError):
                BatchLedger.current()
            # An independent reader still sees the old committed state until
            # the run-start transaction commits, even after _recover returns.
            with sqlite3.connect(store.path) as reader:
                assert reader.execute('SELECT state FROM send_batches WHERE id=?', (armed.id,)).fetchone()[0] == 'DISPATCH_ARMED'
            checks.append(phase)

    monkeypatch.setattr(restarted, '_recover', gated_recovery)
    with restarted:
        assert checks == ['before_recovery', 'after_recovery_before_commit']
        assert state(store, prepared) == 'REJECTED'
        assert state(store, armed) == 'UNCONFIRMED'
        assert restarted.reserve(sender, 2).recipient_ids == prepared.recipient_ids


def test_failed_startup_recovery_does_not_publish_run_or_partial_release(store, monkeypatch):
    sender = seed(store, 2)
    prepared, armed = make_orphans(store, sender)
    restarted = BatchLedger(store.db)
    recover = restarted._recover
    def fail_after_recovery(conn):
        recover(conn)
        raise sqlite3.OperationalError('startup interrupted')
    monkeypatch.setattr(restarted, '_recover', fail_after_recovery)
    with pytest.raises(LedgerError):
        restarted.__enter__()
    assert not restarted.running and BatchLedger._active is None
    assert state(store, prepared) == 'PREPARED' and state(store, armed) == 'DISPATCH_ARMED'
    with pytest.raises(LedgerError):
        restarted.reserve(sender, 1)
