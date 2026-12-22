"""Focused 3A freeze review: activation representation and pre-cutover behavior."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from mail_engine.automation.batch_queue import SenderRowQueue
from mail_engine.config import config
from mail_engine.sender import SenderManager
from mail_engine.stats.batch_ledger import BatchLedger
from mail_engine.stats.sender_accounting import SenderAccountingStore
from mail_engine.stats.schema_v3 import TABLES
from mail_engine.stats.sqlite_manager import SchemaManager, DatabaseManager
from tests.integration.test_persistent_entities import store
from tests.integration.test_batch_ledger import seed, dispatch
from tests.integration.test_sender_accounting import stage, storage_attempt
from tests.integration.test_sender_accounting_migration import version_two


def test_v2_and_unactivated_v3_use_identical_current_eligibility_and_queue(tmp_path):
    path = tmp_path / 'automation.db'
    campaign, _ = version_two(path)
    statuses = [None, '', 'PENDING', 'PENDING:3', 'NOT_LOGINED', 'FAILED',
                'LOGGED_IN', '792', 'L(88)', 'R(98)', 'USED', 'BLOCKED', 'NEED_VERIFICATION']
    expected = []
    with sqlite3.connect(path) as conn:
        for n, status in enumerate(statuses):
            sender = conn.execute("""INSERT INTO senders(email,folder,campaign_id,status,original_row)
                VALUES (?,'old-name',?,?,?)""", (f'eligibility{n}@example.test',campaign,status,n+100)).lastrowid
            if n < 7:
                expected.append(sender)
        for n, (restriction,active,present) in enumerate([
            ('BLOCKED',1,1),('NEED_VERIFICATION',1,1),(None,0,1),(None,1,0)]):
            conn.execute("""INSERT INTO senders(email,folder,campaign_id,status,restriction,active,source_present)
                VALUES (?,'old-name',?,'PENDING',?,?,?)""",
                (f'excluded{n}@example.test',campaign,restriction,active,present))

    def current_runtime():
        # Use actual manager/queue methods on the same DB before and after migration.
        # The adapter only avoids DatabaseManager automatically migrating the v2 baseline.
        with sqlite3.connect(path) as conn:
            conn.row_factory = sqlite3.Row
            manager = SenderManager.__new__(SenderManager)
            manager.db = SimpleNamespace(campaign_id=campaign,
                fetch_all=lambda sql,args: conn.execute(sql,args).fetchall())
            available = manager.get_available_rows()
            pending = sorted(manager.get_pending_rows())
            deferred = manager.get_deferred_retry_rows()
            queue = SenderRowQueue(available, refill=manager.get_pending_rows, max_serves=1)
            handed_out = []
            while (sender := queue.next_row()) is not None:
                handed_out.append(sender)
                queue.release(sender)
            return available, pending, deferred, handed_out

    before = current_runtime()
    assert before[0] == before[3] == expected
    assert before[1] == expected[2:] and before[2] == [expected[4]]
    SchemaManager.init_db(str(path))
    assert current_runtime() == before
    with sqlite3.connect(path) as conn:
        assert conn.execute('SELECT DISTINCT enrollment_state,allowed_total FROM sender_retry_budgets').fetchall() == [('REQUIRES_ENROLLMENT',0)]
        for table in ('campaign_sender_policy','campaign_sender_policy_activations','sender_attempts','sender_attempt_batches'):
            assert conn.execute(f'SELECT count(*) FROM {table}').fetchone()[0] == 0


def test_activation_is_separate_append_only_and_policy_is_fully_immutable(store):
    seed(store, 1)
    with BatchLedger(store.db) as ledger:
        _, first = stage(ledger)
        _, second = stage(ledger, operation='next-policy', retry_delay_seconds=300)
        assert 'activated_at' not in first and 'retired_at' not in first
        sql = """INSERT INTO campaign_sender_policy_activations
            (campaign_id,activation_sequence,cycle_id,policy_id,operation_id,activated_at,reason)
            VALUES (?,?,?,?,?,?,'explicit activation fixture')"""
        def args(sequence, policy, stamp):
            return (ledger.campaign_id,sequence,ledger.cycle_id,policy['id'],f'activation-{sequence}',stamp)
        first_args = args(1,first,'2026-09-21T00:00:00.000Z')
        def worker_checks():
            conn = store.db.connection_manager.get_conn()
            assert conn.execute('PRAGMA foreign_keys').fetchone()[0] == 1
            conn.execute(sql,first_args)
            for statement in (
                'UPDATE campaign_sender_policy SET created_at=created_at',
                'DELETE FROM campaign_sender_policy',
                'UPDATE campaign_sender_policy_activations SET activated_at=activated_at',
                'DELETE FROM campaign_sender_policy_activations',
                'INSERT OR REPLACE INTO campaign_sender_policy SELECT * FROM campaign_sender_policy',
                'INSERT OR REPLACE INTO campaign_sender_policy_activations SELECT * FROM campaign_sender_policy_activations',
            ):
                with pytest.raises(sqlite3.IntegrityError):
                    conn.execute(statement)
            for invalid in (
                args(3,second,'2026-09-22T00:00:00.000Z'),  # no sequence gaps
                args(2,second,'2026-09-20T00:00:00.000Z'),  # no earlier boundary
                args(2,second,'2026-09-21T00:00:00.000Z'),  # no ambiguous ties
                args(2,first,'2026-09-22T00:00:00.000Z'),   # no reactivation
                args(2,second,'2026-09-22T00:00:00+05:30'),
                ('other-campaign',1,ledger.cycle_id,second['id'],'wrong-owner','2026-09-22T00:00:00.000Z'),
            ):
                with pytest.raises(sqlite3.IntegrityError):
                    conn.execute(sql,invalid)
            conn.execute(sql,args(2,second,'2026-09-22T00:00:00.000Z'))
            store.db.close()
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(worker_checks).result()
        assert dict(store.db.fetch_one('SELECT * FROM campaign_sender_policy WHERE id=?',(first['id'],))) == first
        assert store.db.fetch_one('SELECT activated_at FROM campaign_sender_policy_activations WHERE activation_sequence=1')[0] == first_args[-1]
        assert store.db.fetch_one('SELECT policy_id FROM campaign_sender_policy_activations ORDER BY activation_sequence DESC LIMIT 1')[0] == second['id']
        assert store.db.fetch_one('SELECT allowed_total FROM sender_retry_budgets')[0] == 0


def test_migrated_sender_facts_distinguish_unknown_history_from_exhaustion(tmp_path,monkeypatch):
    path = tmp_path / 'automation.db'
    version_two(path)
    monkeypatch.setattr(config,'DB_PATH',str(path))
    monkeypatch.setattr(config,'ACTIVE_FOLDER','old-name')
    DatabaseManager.reset_instance()
    try:
        db = DatabaseManager()  # normal guarded v2-to-v3 initialization
        with BatchLedger(db) as ledger:
            facts = SenderAccountingStore(ledger).sender_facts(23)
            assert facts['budget_enrollment'] == 'REQUIRES_ENROLLMENT'
            assert facts['enrolled'] is False and facts['allowed_total'] == 0
            assert facts['remaining_attempts'] is None
            assert facts['historical_sender_attempts'] is None
            assert facts['historical_attempt_coverage'] == 'LEGACY_UNKNOWN'
            assert facts['recorded_sender_attempts'] == 0
            assert facts['batches_without_attempt_attribution'] == facts['batch_reservations'] == 6
            for table in ('campaign_sender_policy','campaign_sender_policy_activations','sender_day_work','sender_attempt_batches'):
                assert db.fetch_one(f'SELECT count(*) FROM {table}')[0] == 0
    finally:
        DatabaseManager.reset_instance()


def test_all_batch_states_have_exact_groups_without_invented_attribution(store):
    sender = seed(store, 21)
    with BatchLedger(store.db) as ledger:
        api = SenderAccountingStore(ledger)  # neither stage nor activate
        states = ('CONFIRMED','UNCONFIRMED','DISPATCH_ARMED','PREPARED','RESERVED','REJECTED')
        for size, state in enumerate(states,1):
            batch = ledger.reserve(sender,size)
            if state in ('CONFIRMED','UNCONFIRMED','DISPATCH_ARMED'):
                dispatch(ledger,batch)
            elif state == 'PREPARED':
                ledger.prepare(batch.id)
            if state in ('CONFIRMED','UNCONFIRMED','REJECTED'):
                ledger.record_result(batch.id,state == 'CONFIRMED')
        facts = api.sender_facts(sender)
        assert (facts['confirmed_messages'],facts['confirmed_recipients']) == (1,1)
        assert (facts['held_messages'],facts['held_recipients']) == (2,5)
        assert facts['reserved_messages'] == 2
        assert facts['batch_reservations'] == facts['batches_without_attempt_attribution'] == 6
        assert facts['recorded_sender_attempts'] == 0
        assert facts['historical_sender_attempts'] is None
        assert facts['remaining_attempts'] is None and facts['allowed_total'] is None
        assert facts['budget_enrollment'] == 'NOT_INITIALIZED'
        for table in ('sender_day_work','sender_attempts','sender_attempt_batches'):
            assert store.db.fetch_one(f'SELECT count(*) FROM {table}')[0] == 0


@pytest.mark.parametrize('attempt_state',['CLAIMED','ACTIVE','FINISHED','INTERRUPTED'])
@pytest.mark.parametrize('batch_state',['RESERVED','PREPARED','DISPATCH_ARMED','CONFIRMED','UNCONFIRMED','REJECTED'])
def test_worker_sql_association_requires_open_attempt_and_reserved_batch(store,attempt_state,batch_state):
    sender = seed(store, 1)
    with BatchLedger(store.db) as ledger:
        _, policy = stage(ledger)
        attempt = storage_attempt(store,ledger,policy,sender)
        if attempt_state == 'ACTIVE':
            store.db.execute("UPDATE sender_attempts SET state='ACTIVE'")
        elif attempt_state in ('FINISHED','INTERRUPTED'):
            outcome = 'SESSION_FAILED' if attempt_state == 'FINISHED' else 'INTERRUPTED'
            store.db.execute('UPDATE sender_attempts SET state=?,outcome=?,ended_at=CURRENT_TIMESTAMP', (attempt_state,outcome))
        batch = ledger.reserve(sender,1)
        if batch_state in ('DISPATCH_ARMED','CONFIRMED','UNCONFIRMED'):
            dispatch(ledger,batch)
        elif batch_state == 'PREPARED':
            ledger.prepare(batch.id)
        if batch_state in ('CONFIRMED','UNCONFIRMED','REJECTED'):
            ledger.record_result(batch.id,batch_state == 'CONFIRMED')
        def worker_insert():
            conn = store.db.connection_manager.get_conn()
            assert conn.execute('PRAGMA foreign_keys').fetchone()[0] == 1
            sql = 'INSERT INTO sender_attempt_batches(batch_id,attempt_id,campaign_id,cycle_id,sender_id,run_id) VALUES (?,?,?,?,?,?)'
            args = (batch.id,attempt,ledger.campaign_id,ledger.cycle_id,sender,ledger.run_id)
            with pytest.raises(sqlite3.IntegrityError,match='ownership'):
                conn.execute(sql,(*args[:3],'wrong-cycle',*args[4:]))
            if batch_state == 'RESERVED' and attempt_state in ('CLAIMED','ACTIVE'):
                conn.execute(sql,args)
                with pytest.raises(sqlite3.IntegrityError,match='ownership'):
                    conn.execute(sql.replace('INSERT INTO','INSERT OR REPLACE INTO'),args)
            else:
                with pytest.raises(sqlite3.IntegrityError,match='ownership'):
                    conn.execute(sql,args)
            store.db.close()
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(worker_insert).result()


@pytest.mark.parametrize('verb',['INSERT OR REPLACE INTO','REPLACE INTO'])
def test_all_accounting_tables_reject_replacement_with_recursive_triggers_off(store,verb):
    sender = seed(store,1)
    with BatchLedger(store.db) as ledger:
        api, policy = stage(ledger)
        _, next_policy = stage(ledger,operation='future-policy',retry_delay_seconds=300)
        attempt = storage_attempt(store,ledger,policy,sender)
        batch = ledger.reserve(sender,1)
        with ledger._write() as conn:
            api.associate_reserved_batch(conn,batch.id,attempt)
        store.db.execute("""INSERT INTO campaign_sender_policy_activations
            (campaign_id,activation_sequence,cycle_id,policy_id,operation_id,activated_at,reason)
            VALUES (?,1,?,?,'activation','2026-09-21T00:00:00.000Z','review fixture')""",
            (ledger.campaign_id,ledger.cycle_id,policy['id']))
        store.db.execute("""INSERT INTO sender_attempt_events
            (operation_id,attempt_id,campaign_id,cycle_id,sender_id,run_id,event_kind,reason)
            VALUES ('attempt-event',?,?,?,?,?,'CLAIMED','original observation')""",
            (attempt,ledger.campaign_id,ledger.cycle_id,sender,ledger.run_id))
        store.db.execute("""INSERT INTO sender_budget_events
            (operation_id,campaign_id,cycle_id,sender_id,event_kind,previous_allowance,new_allowance,reason)
            VALUES ('budget-event',?,?,?,'ENROLLED',0,4,'original allowance')""",
            (ledger.campaign_id,ledger.cycle_id,sender))

        def worker_checks():
            conn = store.db.connection_manager.get_conn()
            conn.execute('PRAGMA recursive_triggers=OFF')
            assert conn.execute('PRAGMA recursive_triggers').fetchone()[0] == 0
            assert conn.execute('PRAGMA foreign_keys').fetchone()[0] == 1

            def snapshot():
                return {table: [tuple(row) for row in conn.execute(f'SELECT * FROM {table} ORDER BY rowid')]
                        for table in TABLES}

            original = snapshot()
            rows = {table: dict(conn.execute(f'SELECT * FROM {table} ORDER BY rowid LIMIT 1').fetchone())
                    for table in TABLES}
            terminal = dict(state='FINISHED',outcome='SESSION_FAILED',ended_at='2026-09-21 01:00:00')
            cases = [
                ('sender_retry_budgets',dict(allowed_total=1)),
                ('sender_retry_budgets',dict(allowed_total=0,enrollment_state='REQUIRES_ENROLLMENT',policy_id=None,enrolled_at=None)),
                ('sender_day_work',dict(target_messages=99,policy_id=next_policy['id'])),
                # Isolate each attempt UNIQUE conflict; no open-index collision in the first three.
                ('sender_attempts',terminal | dict(claim_request_id='new-claim',ordinal=2)),
                ('sender_attempts',terminal | dict(id='new-attempt',ordinal=2)),
                ('sender_attempts',terminal | dict(id='new-attempt',claim_request_id='new-claim')),
                # Distinct ID, claim and ordinal: conflict ONLY with the partial open index.
                ('sender_attempts',dict(id='new-attempt',claim_request_id='new-claim',ordinal=2)),
                ('sender_attempt_events',dict(operation_id='new-operation',reason='rewritten by id')),
                ('sender_attempt_events',dict(id=99,reason='rewritten by operation')),
                ('sender_budget_events',dict(operation_id='new-operation',reason='rewritten by id')),
                ('sender_budget_events',dict(id=99,reason='rewritten by operation')),
                ('sender_legacy_baselines',dict(raw_status='fabricated',raw_rounds_completed=999)),
                ('campaign_sender_policy',dict(operation_id='new-policy-op',version=3,retry_attempts=99)),
                ('campaign_sender_policy',dict(id='new-policy',version=3,retry_attempts=99)),
                ('campaign_sender_policy',dict(id='new-policy',operation_id='new-policy-op',retry_attempts=99)),
                ('campaign_sender_policy_activations',dict(policy_id=next_policy['id'],operation_id='new-activation',activated_at='2026-09-22T00:00:00.000Z')),
                ('campaign_sender_policy_activations',dict(activation_sequence=2,operation_id='new-activation',activated_at='2026-09-22T00:00:00.000Z')),
                ('campaign_sender_policy_activations',dict(activation_sequence=2,policy_id=next_policy['id'],activated_at='2026-09-22T00:00:00.000Z')),
                ('sender_attempt_batches',dict(created_at='2026-09-22 00:00:00')),
            ]
            assert {table for table,_ in cases} == set(TABLES)
            for table, changes in cases:
                candidate = rows[table] | changes
                sql = f'{verb} {table} ({",".join(candidate)}) VALUES ({",".join("?" for _ in candidate)})'
                with pytest.raises(sqlite3.IntegrityError) as error:
                    conn.execute(sql,tuple(candidate.values()))
                if table in ('sender_retry_budgets','sender_day_work','sender_attempts',
                             'sender_attempt_events','sender_budget_events','sender_legacy_baselines'):
                    assert 'replacement is forbidden' in str(error.value), (table,changes)
                assert snapshot() == original, (verb,table,changes)

            # New guards do not block legitimate UPDATE transitions. Enrollment
            # was already exercised by storage_attempt; now grant and complete.
            conn.execute('UPDATE sender_retry_budgets SET allowed_total=6')
            conn.execute("UPDATE sender_attempts SET state='ACTIVE',started_at=CURRENT_TIMESTAMP,login_at=CURRENT_TIMESTAMP")
            conn.execute("""UPDATE sender_attempts SET state='FINISHED',outcome='SESSION_FAILED',
                ended_at=CURRENT_TIMESTAMP,next_retry_at='2026-09-22 00:00:00'""")
            assert conn.execute('SELECT allowed_total FROM sender_retry_budgets').fetchone()[0] == 6
            finished = dict(conn.execute('SELECT * FROM sender_attempts').fetchone())
            assert finished['state'] == 'FINISHED' and finished['login_at'] is not None
            assert finished['next_retry_at'] == '2026-09-22 00:00:00'
            # New non-conflicting attempt inserts still work after completion.
            next_attempt = finished | dict(id='next-attempt',claim_request_id='next-claim',ordinal=2,
                state='CLAIMED',outcome=None,started_at=None,login_at=None,ended_at=None,next_retry_at=None)
            conn.execute(f'INSERT INTO sender_attempts ({",".join(next_attempt)}) VALUES ({",".join("?" for _ in next_attempt)})',
                         tuple(next_attempt.values()))
            assert conn.execute('SELECT count(*) FROM sender_attempts').fetchone()[0] == 2
            store.db.close()

        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(worker_checks).result()
