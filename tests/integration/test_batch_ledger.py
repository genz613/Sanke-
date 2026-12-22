"""Real temporary SQLite, simulated UI, and abrupt process exits; never send mail."""

import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest

from mail_engine.config import config
from mail_engine.stats import DatabaseManager
from mail_engine.stats.batch_ledger import BatchLedger, LedgerError
from mail_engine.stats.campaigns import ensure_campaign, rename_campaign
from tests.integration.test_persistent_entities import store, write, entity


def seed(store, count=5):
    write(store.sp, ['Email','Password','Status'], [['s@example.test','pw','']])
    write(store.rp, ['Email','Status'], [[f'r{i}@example.test',''] for i in range(count)])
    store.sync.import_from_excel()
    return entity(store, 'senders', 's@example.test')['id']


def state(store, batch):
    return store.db.fetch_one('SELECT state FROM send_batches WHERE id=?', (batch.id,))[0]


def dispatch(ledger, batch):
    ledger.prepare(batch.id)
    ledger.arm(batch.id)


def test_exact_counts_atomic_and_idempotent_across_resume(store):
    sender_id = seed(store)
    with BatchLedger(store.db) as ledger:
        campaign, cycle, run = ledger.campaign_id, ledger.cycle_id, ledger.run_id
        first = ledger.reserve(sender_id, 3)
        dispatch(ledger, first)
        ledger.record_result(first.id, True)
        ledger.record_result(first.id, True)
        second = ledger.reserve(sender_id, 22)  # actual remaining size is two
        dispatch(ledger, second)
        ledger.record_result(second.id, False)
        assert ledger.totals(sender_id) == dict(confirmed_messages=1, confirmed_recipients=3,
                                                held_recipients=2, attempts=2)
        assert ledger.reserve(sender_id, 22) is None
    DatabaseManager.reset_instance()
    store.db = DatabaseManager()
    with BatchLedger(store.db) as resumed:
        assert (resumed.campaign_id, resumed.cycle_id) == (campaign, cycle)
        assert resumed.run_id != run
        assert resumed.totals(sender_id)['confirmed_recipients'] == 3
        assert resumed.totals(sender_id, run_id=resumed.run_id)['attempts'] == 0
        assert resumed.reserve(sender_id, 22) is None


def test_daily_recipient_cap_counts_committed_and_unconfirmed_batches_across_runs(store, monkeypatch):
    sender_id = seed(store, count=10)
    monkeypatch.setattr(config, 'DAILY_RECIPIENT_CAP', 5)
    monkeypatch.setattr(config, 'BCC_PER_EMAIL_MIN', 2)
    with BatchLedger(store.db) as ledger:
        batch = ledger.reserve(sender_id, 3)
        dispatch(ledger, batch)
        ledger.record_result(batch.id, True)
    with BatchLedger(store.db) as resumed:
        batch = resumed.reserve(sender_id, 3)
        assert len(batch.recipient_ids) == 2
        dispatch(resumed, batch)
        resumed.record_result(batch.id, False)
        assert resumed.reserve(sender_id, 3) is None
        assert resumed.totals(sender_id)['confirmed_recipients'] == 3
        assert resumed.totals(sender_id)['held_recipients'] == 2
        # A retry also respects the calculated email maximum, even when many BCC slots remain.
        monkeypatch.setattr(config, 'DAILY_RECIPIENT_CAP', 100)
        monkeypatch.setattr(config, 'EMAILS_PER_ACCOUNT_MAX', 2)
        assert resumed.reserve(sender_id, 3) is None


@pytest.mark.parametrize('stage,expected,status', [
    ('RESERVED','REJECTED',None), ('PREPARED','REJECTED',None),
    ('DISPATCH_ARMED','UNCONFIRMED','SEND_UNCONFIRMED'), ('CONFIRMED','CONFIRMED','USED'),
    ('ARM_COMMIT_INTERRUPTED','REJECTED',None),
    ('CONFIRM_COMMIT_INTERRUPTED','UNCONFIRMED','SEND_UNCONFIRMED'),
])
def test_process_killed_at_boundary_recovers_only_proven_safe_batches(store, stage, expected, status):
    sender_id = seed(store, 2)
    # This legacy row has no owning batch and must remain unavailable.
    store.db.execute("UPDATE recipients SET status='PROCESSING' WHERE email='r1@example.test'")
    script = '''
import os, sys
from mail_engine.config import config
config.DB_PATH, config.ACTIVE_FOLDER = sys.argv[1:3]
from mail_engine.stats import DatabaseManager
from mail_engine.stats.batch_ledger import BatchLedger
db = DatabaseManager()
real = db.connection_manager.get_conn()
class InterruptedCommit:
    def __getattr__(self, name): return getattr(real, name)
    def commit(self):
        row = real.execute('SELECT state FROM send_batches LIMIT 1').fetchone()
        if row and ((sys.argv[4] == 'ARM_COMMIT_INTERRUPTED' and row[0] == 'DISPATCH_ARMED') or
                    (sys.argv[4] == 'CONFIRM_COMMIT_INTERRUPTED' and row[0] == 'CONFIRMED')):
            os._exit(73)
        real.commit()
db.connection_manager.get_conn = lambda: InterruptedCommit()
with BatchLedger(db) as ledger:
    batch = ledger.reserve(int(sys.argv[3]), 22)
    if sys.argv[4] != 'RESERVED': ledger.prepare(batch.id)
    if sys.argv[4] not in ('RESERVED','PREPARED'): ledger.arm(batch.id)
    if sys.argv[4] in ('CONFIRMED','CONFIRM_COMMIT_INTERRUPTED'): ledger.record_result(batch.id, True)
    os._exit(73)
'''
    result = subprocess.run([sys.executable, '-B', '-c', script, str(store.path), config.ACTIVE_FOLDER,
                             str(sender_id), stage], capture_output=True, text=True)
    assert result.returncode == 73, result.stderr
    with BatchLedger(store.db) as ledger:
        batch = store.db.fetch_one('SELECT * FROM send_batches')
        assert batch['state'] == expected
        assert entity(store, 'recipients', 'r0@example.test')['status'] == status
        assert entity(store, 'recipients', 'r1@example.test')['status'] == 'PROCESSING'
        assert bool(ledger.reserve(sender_id, 22)) == (expected == 'REJECTED')


def test_finalization_failure_rolls_back_recipients_accounting_and_stops_run(store):
    sender_id = seed(store)
    with pytest.raises(LedgerError):
        with BatchLedger(store.db) as ledger:
            batch = ledger.reserve(sender_id, 3)
            dispatch(ledger, batch)
            store.db.execute("""CREATE TRIGGER break_confirm BEFORE UPDATE OF status ON recipients
                WHEN NEW.status='USED' BEGIN SELECT RAISE(ABORT,'disk write simulation'); END""")
            with pytest.raises(LedgerError):
                ledger.record_result(batch.id, True)
            assert ledger.failed.is_set()
            assert state(store, batch) == 'DISPATCH_ARMED'
            assert ledger.totals(sender_id)['confirmed_recipients'] == 0
            assert len(store.db.fetch_all("SELECT id FROM recipients WHERE status='PROCESSING'")) == 3
            with pytest.raises(LedgerError):
                ledger.reserve(sender_id, 2)
    store.db.execute('DROP TRIGGER break_confirm')
    with BatchLedger(store.db):
        assert state(store, batch) == 'UNCONFIRMED'


def test_reservation_failure_is_atomic(store):
    sender_id = seed(store)
    with pytest.raises(LedgerError):
        with BatchLedger(store.db) as ledger:
            store.db.execute("""CREATE TRIGGER break_reserve BEFORE UPDATE ON recipients
                WHEN NEW.email='r1@example.test' BEGIN SELECT RAISE(ABORT,'interrupted'); END""")
            ledger.reserve(sender_id, 3)
    assert not store.db.fetch_all('SELECT * FROM send_batches')
    assert not store.db.fetch_all('SELECT * FROM send_batch_recipients')
    assert not store.db.fetch_all("SELECT * FROM recipients WHERE status='PROCESSING'")


def test_parallel_reservations_do_not_overlap(store):
    sender_id = seed(store, 30)
    with BatchLedger(store.db) as ledger:
        with ThreadPoolExecutor(max_workers=4) as pool:
            batches = list(pool.map(lambda _: ledger.reserve(sender_id, 7), range(4)))
        ids = [key for batch in batches for key in batch.recipient_ids]
        assert len(ids) == len(set(ids)) == 28


def test_second_process_cannot_recover_active_run(store):
    sender_id = seed(store)
    with BatchLedger(store.db) as ledger:
        batch = ledger.reserve(sender_id, 2)
        dispatch(ledger, batch)
        script = '''
import sys
from mail_engine.config import config
config.DB_PATH, config.ACTIVE_FOLDER = sys.argv[1:3]
from mail_engine.stats import DatabaseManager
DatabaseManager()
'''
        result = subprocess.run([sys.executable, '-B', '-c', script, str(store.path), config.ACTIVE_FOLDER],
                                capture_output=True, text=True)
        assert result.returncode != 0
        assert 'already in use' in result.stderr
        assert state(store, batch) == 'DISPATCH_ARMED'


def test_ledger_scope_and_foreign_keys_reject_other_campaign(store):
    sender_id = seed(store)
    conn = store.db.connection_manager.get_conn()
    other = ensure_campaign(conn, 'other')
    foreign = conn.execute("INSERT INTO recipients(email,folder,campaign_id) VALUES ('r0@example.test','other',?)",
                           (other,)).lastrowid
    with BatchLedger(store.db) as ledger:
        batch = ledger.reserve(sender_id, 1)
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute('INSERT INTO send_batch_recipients VALUES (?,?,?,?)',
                         (batch.id, foreign, ledger.campaign_id, 'r0@example.test'))
        assert batch.recipient_ids != (foreign,)


def test_reorder_deletion_and_import_cannot_release_owned_batch(store):
    from mail_engine.recipient import RecipientManager
    sender_id = seed(store, 2)
    with BatchLedger(store.db) as ledger:
        batch = ledger.reserve(sender_id, 1)
        dispatch(ledger, batch)
        ledger.record_result(batch.id, 'SEND_UNCONFIRMED')
        write(store.rp, ['Email','01-01-2000'], [['r1@example.test',''],['r0@example.test','']])
        store.sync.import_from_excel()
        RecipientManager().update_batch_status(batch.recipient_ids, None)
        assert entity(store, 'recipients', 'r0@example.test')['status'] == 'SEND_UNCONFIRMED'
        write(store.rp, ['Email','Status'], [['r1@example.test','']])
        store.sync.import_from_excel()
        assert store.db.fetch_one('SELECT count(*) FROM send_batch_recipients')[0] == 1
        assert not entity(store, 'recipients', 'r0@example.test')['active']


def test_terminal_batch_conflict_fails_closed(store):
    sender_id = seed(store)
    with pytest.raises(LedgerError):
        with BatchLedger(store.db) as ledger:
            batch = ledger.reserve(sender_id, 1)
            dispatch(ledger, batch)
            ledger.record_result(batch.id, 'SEND_UNCONFIRMED')
            ledger.record_result(batch.id, True)
    assert state(store, batch) == 'UNCONFIRMED'


def test_folder_move_preserves_campaign_cycle_entities_and_batches(store, monkeypatch):
    # Move an already populated legacy/shared fixture to its per-campaign home.
    sender_id = seed(store, 2)
    with BatchLedger(store.db) as ledger:
        batch = ledger.reserve(sender_id, 1)
        dispatch(ledger, batch)
        ledger.record_result(batch.id, 'SEND_UNCONFIRMED')
        campaign, cycle = ledger.campaign_id, ledger.cycle_id
    original_id = entity(store, 'recipients', 'r0@example.test')['id']
    DatabaseManager.reset_instance()
    folder = store.path.parent / 'renamed'
    folder.mkdir()
    relocated = folder / 'automation.db'
    store.path.rename(relocated)
    monkeypatch.setattr(config, 'DB_PATH', str(relocated))
    monkeypatch.setattr(config, 'ACTIVE_FOLDER', 'renamed')
    store.db = DatabaseManager()
    with BatchLedger(store.db) as ledger:
        assert (ledger.campaign_id, ledger.cycle_id) == (campaign, cycle)
        assert state(store, batch) == 'UNCONFIRMED'
        row = store.db.fetch_one('SELECT * FROM recipients WHERE id=?', (original_id,))
        assert row['folder'] == 'renamed' and row['status'] == 'SEND_UNCONFIRMED'
    # A second rename follows the stored home UUID too.
    DatabaseManager.reset_instance()
    again = folder.with_name('renamed-again')
    folder.rename(again)
    monkeypatch.setattr(config, 'DB_PATH', str(again / 'automation.db'))
    monkeypatch.setattr(config, 'ACTIVE_FOLDER', 'renamed-again')
    store.db = DatabaseManager()
    with BatchLedger(store.db) as ledger:
        assert ledger.campaign_id == campaign


def test_explicit_metadata_rename_is_atomic_and_rejects_collision(store):
    sender_id = seed(store)
    campaign = store.db.campaign_id
    conn = store.db.connection_manager.get_conn()
    ensure_campaign(conn, 'taken')
    with pytest.raises(sqlite3.IntegrityError):
        rename_campaign(conn, campaign, 'taken')
    assert store.db.fetch_one('SELECT folder FROM senders WHERE id=?', (sender_id,))[0] == 'campaign-a'
    rename_campaign(conn, campaign, 'new-name')
    row = store.db.fetch_one('SELECT * FROM senders WHERE id=?', (sender_id,))
    assert row['campaign_id'] == campaign and row['folder'] == 'new-name'


@pytest.mark.parametrize('click_result', [True, False, 'exception', 'missing'])
def test_real_compose_records_marker_before_send_and_quarantines_ambiguity(store, monkeypatch, click_result):
    from tests.unit.test_compose_lifecycle import sender as fake_ui
    sender_id = seed(store, 2)
    monkeypatch.setattr(config, 'EMAILS_PER_ACCOUNT_MIN', 1)
    monkeypatch.setattr(config, 'EMAILS_PER_ACCOUNT_MAX', 1)
    monkeypatch.setattr(config, 'BCC_PER_EMAIL_MIN', 22)
    monkeypatch.setattr(config, 'BCC_PER_EMAIL_MAX', 22)
    monkeypatch.setattr(config, 'EMAIL_DELAY_SECONDS', 0)
    monkeypatch.setattr(config, 'TO_FIELD', False)
    with BatchLedger(store.db) as ledger:
        ui = fake_ui()
        ui._batch_ledger = ledger
        ui.sender_row = sender_id
        ui.content_mgr.get_random_subject.return_value = 'Subject'
        ui.content_mgr.get_random_template.return_value = 'Body'
        ui._recover_mailbox = Mock(return_value=False)
        observed = []

        def click(key, **kwargs):
            if key == 'SEND_BUTTON':
                # Independent connection proves marker is committed, not merely staged.
                with sqlite3.connect(store.path) as reader:
                    observed.append(reader.execute('SELECT state FROM send_batches').fetchone()[0])
                if click_result == 'missing':
                    return False
                kwargs['before_click']()
                if click_result == 'exception':
                    raise RuntimeError('connection lost after click')
                return click_result
            return True

        ui.utils.safe_click_any.side_effect = click
        success, count = ui.send_process()
        assert observed == ['DISPATCH_ARMED']
        assert (success, count) == ((True, 1) if click_result is True else
                                    (True, 0) if click_result == 'missing' else (False, 0))
        assert ledger.totals(sender_id)['confirmed_recipients'] == (2 if click_result is True else 0)
        assert ledger.totals(sender_id)['held_recipients'] == (2 if click_result in (False, 'exception') else 0)
        if click_result == 'missing':
            assert store.db.fetch_one('SELECT state,reason FROM send_batches')[:] == ('REJECTED','SEND_NOT_INVOKED')
            assert len(ledger.reserve(sender_id, 22).recipient_ids) == 2
        ui.recipient_mgr.update_batch_status.assert_not_called()


def test_arm_failure_prevents_send_click(store, monkeypatch):
    from tests.unit.test_compose_lifecycle import sender as fake_ui
    sender_id = seed(store)
    with pytest.raises(LedgerError):
        with BatchLedger(store.db) as ledger:
            ui = fake_ui()
            ui._batch_ledger = ledger
            ui._active_batch = ledger.reserve(sender_id, 1).id
            store.db.execute("""CREATE TRIGGER break_arm BEFORE UPDATE OF state ON send_batches
                WHEN NEW.state='DISPATCH_ARMED' BEGIN SELECT RAISE(ABORT,'write failure'); END""")
            with pytest.raises(LedgerError):
                ui._compose_and_send('', 'r0@example.test', 'Subject', 'Body')
            assert 'SEND_BUTTON' not in ui.clicks
            assert store.db.fetch_one('SELECT state FROM send_batches')[0] == 'PREPARED'


def test_production_sender_requires_durable_run():
    from mail_engine.automation.sender_worker import MailSender
    with pytest.raises(LedgerError, match='active durable campaign run'):
        MailSender(Mock(), sender_row=1)


def test_production_constructor_attaches_active_ledger(store, monkeypatch):
    from mail_engine.automation import sender_worker
    sender_id = seed(store)
    for dependency in ('Locators','LoginUtils','ContentManager'):
        monkeypatch.setattr(sender_worker, dependency, Mock())
    with BatchLedger(store.db) as ledger:
        sender = sender_worker.MailSender(Mock(), sender_row=sender_id)
        assert sender._batch_ledger is ledger
        assert sender.sender_row == sender_id


def test_database_copy_retains_campaign_and_held_batch_identity(store, monkeypatch):
    sender_id = seed(store, 1)
    with BatchLedger(store.db) as ledger:
        batch = ledger.reserve(sender_id, 1)
        dispatch(ledger, batch)
        ledger.record_result(batch.id, 'SEND_UNCONFIRMED')
        campaign = ledger.campaign_id
    destination = store.path.parent / 'copy'
    destination.mkdir()
    copy_path = destination / 'automation.db'
    with sqlite3.connect(copy_path) as copied:
        store.db.connection_manager.get_conn().backup(copied)
    DatabaseManager.reset_instance()
    monkeypatch.setattr(config, 'DB_PATH', str(copy_path))
    monkeypatch.setattr(config, 'ACTIVE_FOLDER', 'copy')
    store.db = DatabaseManager()
    with BatchLedger(store.db) as ledger:
        assert ledger.campaign_id == campaign
        assert state(store, batch) == 'UNCONFIRMED'
        assert ledger.reserve(sender_id, 1) is None
    with sqlite3.connect(store.path) as original:
        assert original.execute('SELECT campaign_id,state FROM send_batches').fetchone() == (campaign,'UNCONFIRMED')


def test_legacy_status_writer_cannot_release_a_confirmed_batch(store):
    from mail_engine.recipient import RecipientManager
    sender_id = seed(store, 1)
    with BatchLedger(store.db) as ledger:
        batch = ledger.reserve(sender_id, 22)
        dispatch(ledger, batch)
        ledger.record_result(batch.id, True)
        RecipientManager().update_batch_status(batch.recipient_ids, None)
        assert entity(store, 'recipients', 'r0@example.test')['status'] == 'USED'
        # History still prevents allocation even if a legacy/raw writer clears status.
        store.db.execute('UPDATE recipients SET status=NULL')
        assert ledger.reserve(sender_id, 22) is None
        assert RecipientManager().get_batch_recipients(22, sender_id) == ([], [])


def test_prepared_batch_rejects_new_restriction_before_send(store):
    sender_id = seed(store, 1)
    with pytest.raises(LedgerError):
        with BatchLedger(store.db) as ledger:
            batch = ledger.reserve(sender_id, 1)
            ledger.prepare(batch.id)
            store.db.execute("UPDATE senders SET restriction='BLOCKED' WHERE id=?", (sender_id,))
            ledger.arm(batch.id)
    assert state(store, batch) == 'PREPARED'


def test_missing_connection_stops_run_without_sending(store, monkeypatch):
    seed(store)
    with pytest.raises(LedgerError):
        with BatchLedger(store.db) as ledger:
            with monkeypatch.context() as patch:
                patch.setattr(store.db.connection_manager, 'get_conn', Mock(side_effect=sqlite3.OperationalError('unavailable')))
                with pytest.raises(LedgerError):
                    ledger.reserve(1, 1)
            assert ledger.failed.is_set()


@pytest.mark.parametrize('interrupt_join', [False, True])
def test_interrupt_waits_for_all_workers_before_releasing_run(interrupt_join):
    from mail_engine.cli import _join_campaign_workers
    ledger = Mock()
    workers = [Mock(), Mock()]
    if interrupt_join:
        workers[0].finished.wait.return_value = True
        workers[0].join.side_effect = [KeyboardInterrupt, None]
    else:
        workers[0].finished.wait.side_effect = [KeyboardInterrupt, False, True]
    workers[1].finished.wait.return_value = True
    with pytest.raises(KeyboardInterrupt):
        _join_campaign_workers(workers, ledger)
    ledger.failed.set.assert_called_once()
    assert workers[0].join.call_count == (2 if interrupt_join else 1)
    workers[1].join.assert_called_once()
