"""Patch 3A storage contracts, exercised with disposable SQLite and no browsers."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest

from mail_engine.stats.batch_ledger import BatchLedger, LedgerError
from mail_engine.stats.campaigns import ensure_campaign, rename_campaign
from mail_engine.stats.sender_accounting import SenderAccountingStore, SenderPolicy
from tests.integration.test_persistent_entities import store
from tests.integration.test_batch_ledger import seed, dispatch


POLICY = dict(business_timezone='Asia/Kolkata', retry_delay_seconds=60, daily_limit_cooldown_seconds=86400)


def stage(ledger, operation='policy-1', **values):
    api = SenderAccountingStore(ledger)
    policy = api.stage_policy(SenderPolicy(**(POLICY | values)), operation_id=operation, reason='operator policy review')
    return api, policy


def storage_attempt(store, ledger, policy, sender, attempt='attempt', day='2026-09-21', ordinal=1, run=None):
    """Populate storage directly: 3A deliberately has no claim/enrollment service."""
    api = SenderAccountingStore(ledger)
    api.store_day_work(sender, day, policy['id'], 4)
    store.db.execute("""UPDATE sender_retry_budgets SET policy_id=?,enrollment_state='ENROLLED',
        allowed_total=4,enrolled_at=CURRENT_TIMESTAMP WHERE campaign_id=? AND cycle_id=? AND sender_id=?""",
        (policy['id'],ledger.campaign_id,ledger.cycle_id,sender))
    store.db.execute("""INSERT INTO sender_attempts
        (id,claim_request_id,campaign_id,cycle_id,sender_id,run_id,policy_id,business_date,ordinal,state)
        VALUES (?,?,?,?,?,?,?,?,?,'CLAIMED')""",
        (attempt, f'claim-{attempt}',ledger.campaign_id,ledger.cycle_id,sender,
         run or ledger.run_id,policy['id'],day,ordinal))
    return attempt


def test_staging_is_idempotent_explicit_and_does_not_activate_or_grant(store):
    sender = seed(store, 1)
    store.db.execute("UPDATE senders SET status='PENDING:3', rounds_completed=9, restriction='NEED_VERIFICATION'")
    with BatchLedger(store.db) as ledger:
        api, first = stage(ledger)
        _, same = stage(ledger)
        assert first == same and 'activated_at' not in first
        assert store.db.fetch_one('SELECT count(*) FROM campaign_sender_policy_activations')[0] == 0
        assert (first['business_timezone'],first['retry_attempts'],first['retry_delay_seconds'],first['daily_limit_cooldown_seconds']) == ('Asia/Kolkata',3,60,86400)
        assert SenderPolicy(**POLICY).initial_allowance == 4
        budget = store.db.fetch_one('SELECT * FROM sender_retry_budgets')
        assert budget['allowed_total'] == 0 and budget['enrollment_state'] == 'REQUIRES_ENROLLMENT'
        baseline = store.db.fetch_one('SELECT * FROM sender_legacy_baselines')
        assert baseline['raw_status'] == 'PENDING:3' and baseline['raw_rounds_completed'] == 9
        assert baseline['raw_restriction'] == 'NEED_VERIFICATION'
        facts = api.sender_facts(sender)
        assert facts['recorded_sender_attempts'] == 0 and facts['historical_sender_attempts'] is None
        assert facts['attempt_coverage'] == 'NOT_ACTIVATED_IN_PATCH_3A'
        assert facts['budget_enrollment'] == 'REQUIRES_ENROLLMENT'
        assert facts['enrolled'] is False and facts['allowed_total'] == 0
        assert facts['remaining_attempts'] is None
        assert facts['historical_attempt_coverage'] == 'LEGACY_UNKNOWN'
        assert store.db.fetch_one('SELECT count(*) FROM sender_budget_events')[0] == 0
        assert store.db.fetch_one('SELECT count(*) FROM sender_attempts')[0] == 0
    with BatchLedger(store.db) as resumed:
        _, same = stage(resumed)
        assert same == first  # campaign cycle survives run restart


@pytest.mark.parametrize('values', [
    {'business_timezone':'not/a/timezone'}, {'business_timezone':' UTC '},
    {'retry_delay_seconds':-1}, {'daily_limit_cooldown_seconds':-1},
    {'retry_attempts':True}, {'retry_attempts':2.5},
])
def test_policy_requires_valid_explicit_snapshot_values(values):
    with pytest.raises(ValueError):
        SenderPolicy(**(POLICY | values))


def test_policy_idempotency_conflict_rolls_back_and_stops_shared_run(store):
    seed(store, 1)
    with pytest.raises(LedgerError, match='operation ID'):
        with BatchLedger(store.db) as ledger:
            stage(ledger)
            stage(ledger, retry_delay_seconds=300)
    assert ledger.failed.is_set()
    assert store.db.fetch_one('SELECT count(*) FROM campaign_sender_policy')[0] == 1


def test_policy_and_day_snapshot_survive_new_policy_restart_import_and_rename(store):
    sender = seed(store, 1)
    with BatchLedger(store.db) as ledger:
        api, first = stage(ledger)
        day = api.store_day_work(sender, '2026-09-21', first['id'], 33)
        assert api.store_day_work(sender, '2026-09-21', first['id'], 33) == day
        _, second = stage(ledger, operation='policy-2', business_timezone='UTC', retry_delay_seconds=300)
        assert second['version'] == 2 and first['version'] == 1
        conn = store.db.connection_manager.get_conn()
        rename_campaign(conn, ledger.campaign_id, 'renamed')
        with pytest.raises(sqlite3.IntegrityError, match='immutable'):
            conn.execute("UPDATE sender_day_work SET target_messages=36")
        with pytest.raises(sqlite3.IntegrityError, match='immutable'):
            conn.execute("UPDATE campaign_sender_policy SET business_timezone='UTC' WHERE id=?", (first['id'],))
    store.sync.import_from_excel()
    with BatchLedger(store.db) as ledger:
        persisted = store.db.fetch_one('SELECT * FROM sender_day_work')
        assert dict(persisted) == day
        assert store.db.fetch_one('SELECT allowed_total FROM sender_retry_budgets')[0] == 0
        assert store.db.fetch_one('SELECT business_timezone FROM campaign_sender_policy WHERE id=?', (day['policy_id'],))[0] == 'Asia/Kolkata'


def test_a_different_work_day_target_is_not_silently_rerolled(store):
    sender = seed(store, 1)
    with pytest.raises(LedgerError, match='cannot be replaced'):
        with BatchLedger(store.db) as ledger:
            api, policy = stage(ledger)
            api.store_day_work(sender, '2026-09-21', policy['id'], 32)
            api.store_day_work(sender, '2026-09-21', policy['id'], 36)
    assert store.db.fetch_one('SELECT target_messages FROM sender_day_work')[0] == 32


def test_stage_commit_is_atomic_with_baselines_and_zero_allowance_budgets(store):
    seed(store, 1)
    store.db.execute("""CREATE TRIGGER fail_baseline BEFORE INSERT ON sender_legacy_baselines
        BEGIN SELECT RAISE(ABORT,'fixture unavailable'); END""")
    with pytest.raises(LedgerError):
        with BatchLedger(store.db) as ledger:
            stage(ledger)
    assert ledger.failed.is_set()
    for table in ('campaign_sender_policy','sender_legacy_baselines','sender_retry_budgets'):
        assert store.db.fetch_one(f'SELECT count(*) FROM {table}')[0] == 0


def test_persistence_read_failure_latches_shared_stop(store, monkeypatch):
    sender = seed(store, 1)
    with pytest.raises(LedgerError, match='read failed'):
        with BatchLedger(store.db) as ledger:
            api, _ = stage(ledger)
            monkeypatch.setattr(store.db.connection_manager,'get_conn',Mock(side_effect=sqlite3.OperationalError('fixture closed')))
            api.sender_facts(sender)
    assert ledger.failed.is_set()


def test_storage_requires_owner_and_never_claims_or_grants_automatically(store):
    ledger = BatchLedger(store.db)
    with pytest.raises(LedgerError):
        SenderAccountingStore(ledger)
    assert not hasattr(SenderAccountingStore, 'claim_sender')
    assert not hasattr(SenderAccountingStore, 'grant_sender_attempts')
    assert not hasattr(SenderAccountingStore, 'activate_policy')


def test_exact_batch_facts_do_not_invent_sender_attempts_or_login_counts(store):
    sender = seed(store, 7)
    with BatchLedger(store.db) as ledger:
        api, _ = stage(ledger)
        confirmed = ledger.reserve(sender, 3)
        dispatch(ledger, confirmed)
        ledger.record_result(confirmed.id, True)
        held = ledger.reserve(sender, 2)
        dispatch(ledger, held)
        ledger.record_result(held.id, False)
        rejected = ledger.reserve(sender, 1)
        ledger.record_result(rejected.id, False)
        facts = api.sender_facts(sender)
        assert facts == dict(recorded_sender_attempts=0,recorded_successful_logins=0,
            batch_reservations=3,confirmed_messages=1,confirmed_recipients=3,
            held_messages=1,held_recipients=2,reserved_messages=0,
            batches_without_attempt_attribution=3,historical_sender_attempts=None,
            budget_enrollment='REQUIRES_ENROLLMENT',allowed_total=0,enrolled=False,
            cycle_recorded_sender_attempts=0,remaining_attempts=None,
            historical_attempt_coverage='LEGACY_UNKNOWN',
            attempt_coverage='NOT_ACTIVATED_IN_PATCH_3A')


def test_attempt_identity_one_open_owner_and_observations_are_durable(store):
    sender = seed(store, 1)
    with BatchLedger(store.db) as ledger:
        api, policy = stage(ledger)
        attempt = storage_attempt(store,ledger,policy,sender)
        with pytest.raises(sqlite3.IntegrityError, match='UNIQUE'):
            storage_attempt(store,ledger,policy,sender,'second',day='2026-09-22',ordinal=2)
        store.db.execute("UPDATE sender_attempts SET state='ACTIVE',login_at='2026-09-21 10:00:00' WHERE id=?", (attempt,))
        with pytest.raises(sqlite3.IntegrityError, match='observations'):
            store.db.execute('UPDATE sender_attempts SET login_at=NULL')
        assert api.sender_facts(sender)['recorded_successful_logins'] == 1
        assert api.sender_facts(sender)['remaining_attempts'] == 3
        store.db.execute("UPDATE sender_attempts SET state='FINISHED',outcome='SESSION_FAILED',ended_at=CURRENT_TIMESTAMP")
        with pytest.raises(sqlite3.IntegrityError, match='reopened'):
            store.db.execute("UPDATE sender_attempts SET state='CLAIMED',outcome=NULL,ended_at=NULL")
        with pytest.raises(sqlite3.IntegrityError, match='deleted'):
            store.db.execute('DELETE FROM sender_attempts')
        with pytest.raises(sqlite3.IntegrityError, match='reset'):
            store.db.execute('UPDATE sender_retry_budgets SET allowed_total=0')


def test_association_is_idempotent_and_must_share_owned_transaction(store):
    sender = seed(store, 1)
    with BatchLedger(store.db) as ledger:
        api, policy = stage(ledger)
        attempt = storage_attempt(store,ledger,policy,sender)
        batch = ledger.reserve(sender, 1)
        conn = store.db.connection_manager.get_conn()
        with ledger._write() as conn:
            assert api.associate_reserved_batch(conn, batch.id, attempt)
            assert not api.associate_reserved_batch(conn, batch.id, attempt)
        assert api.sender_facts(sender)['batches_without_attempt_attribution'] == 0
        with pytest.raises(sqlite3.IntegrityError, match='immutable'):
            conn.execute("UPDATE sender_attempt_batches SET attempt_id='someone-else'")


def test_reservation_and_association_rollback_together(store):
    sender = seed(store, 1)
    with pytest.raises(LedgerError):
        with BatchLedger(store.db) as ledger:
            api, policy = stage(ledger)
            attempt = storage_attempt(store,ledger,policy,sender)
            with ledger._write() as conn:
                # Exercise the future reservation transaction seam without modifying
                # the frozen reserve() implementation or assigning a legacy batch.
                conn.execute("""INSERT INTO send_batches(id,campaign_id,cycle_id,run_id,sender_id,state,recipient_count)
                    VALUES ('new-batch',?,?,?,?,'RESERVED',1)""",
                    (ledger.campaign_id,ledger.cycle_id,ledger.run_id,sender))
                api.associate_reserved_batch(conn,'new-batch',attempt)
                raise sqlite3.OperationalError('lost reservation commit')
    assert store.db.fetch_one('SELECT count(*) FROM sender_attempt_batches')[0] == 0
    assert store.db.fetch_one("SELECT count(*) FROM send_batches WHERE id='new-batch'")[0] == 0


def test_association_outside_transaction_stops_shared_run_without_partial_link(store):
    sender = seed(store, 1)
    with pytest.raises(LedgerError, match='transaction'):
        with BatchLedger(store.db) as ledger:
            api, policy = stage(ledger)
            attempt = storage_attempt(store,ledger,policy,sender)
            batch = ledger.reserve(sender,1)
            api.associate_reserved_batch(store.db.connection_manager.get_conn(),batch.id,attempt)
    assert ledger.failed.is_set()
    assert store.db.fetch_one('SELECT count(*) FROM sender_attempt_batches')[0] == 0


def test_worker_connections_reject_cross_sender_run_and_campaign_associations(store):
    sender = seed(store, 2)
    with BatchLedger(store.db) as ledger:
        api, policy = stage(ledger)
        attempt = storage_attempt(store,ledger,policy,sender)
        first = ledger.reserve(sender,1)
        # Another sender in the SAME campaign is not caught by a batch/campaign FK alone.
        other_sender = store.db.execute("INSERT INTO senders(email,folder,campaign_id) VALUES ('other@example.test','campaign-a',?)", (ledger.campaign_id,))
        second = ledger.reserve(other_sender,1)
        store.db.execute("INSERT INTO send_runs(id,campaign_id,cycle_id,state) VALUES ('other-run',?,?,'FINISHED')", (ledger.campaign_id,ledger.cycle_id))
        store.db.execute("INSERT INTO send_batches(id,campaign_id,cycle_id,run_id,sender_id,state,recipient_count) VALUES ('other-run-batch',?,?,'other-run',?,'RESERVED',1)", (ledger.campaign_id,ledger.cycle_id,sender))
        conn = store.db.connection_manager.get_conn()
        other_campaign = ensure_campaign(conn, 'other-campaign')
        def invalid_links():
            connection = store.db.connection_manager.get_conn()
            assert connection.execute('PRAGMA foreign_keys').fetchone()[0] == 1
            for batch_id, campaign in ((second.id,ledger.campaign_id),('other-run-batch',ledger.campaign_id),(first.id,other_campaign)):
                with pytest.raises(sqlite3.IntegrityError, match='ownership'):
                    connection.execute('INSERT INTO sender_attempt_batches(batch_id,attempt_id,campaign_id,cycle_id,sender_id,run_id) VALUES (?,?,?,?,?,?)',
                                       (batch_id,attempt,campaign,ledger.cycle_id,sender,ledger.run_id))
            with pytest.raises(sqlite3.IntegrityError, match='FOREIGN KEY'):
                connection.execute("INSERT INTO sender_retry_budgets(campaign_id,cycle_id,sender_id) VALUES (?,'wrong-cycle',?)", (ledger.campaign_id,sender))
            store.db.close()
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda _: invalid_links(), range(2)))
        assert store.db.fetch_one('SELECT count(*) FROM sender_attempt_batches')[0] == 0


def test_concurrent_repeated_policy_operation_creates_one_snapshot_and_no_grants(store):
    seed(store, 1)
    with BatchLedger(store.db) as ledger:
        with ThreadPoolExecutor(max_workers=3) as pool:
            snapshots = list(pool.map(lambda _: stage(ledger)[1], range(3)))
        assert snapshots[0] == snapshots[1] == snapshots[2]
        assert store.db.fetch_one('SELECT count(*) FROM campaign_sender_policy')[0] == 1
        assert store.db.fetch_one('SELECT count(*) FROM sender_legacy_baselines')[0] == 1
        assert store.db.fetch_one('SELECT allowed_total FROM sender_retry_budgets')[0] == 0


def test_unenrolled_sender_cannot_have_an_attempt_even_through_direct_sql(store):
    sender = seed(store, 1)
    with BatchLedger(store.db) as ledger:
        api, policy = stage(ledger)
        api.store_day_work(sender,'2026-09-21',policy['id'],4)
        with pytest.raises(sqlite3.IntegrityError, match='explicit enrollment'):
            store.db.execute("""INSERT INTO sender_attempts
                (id,claim_request_id,campaign_id,cycle_id,sender_id,run_id,policy_id,business_date,ordinal,state)
                VALUES ('not-enrolled','request',?,?,?,?,?,'2026-09-21',1,'CLAIMED')""",
                (ledger.campaign_id,ledger.cycle_id,sender,ledger.run_id,policy['id']))
        assert store.db.fetch_one('SELECT count(*) FROM sender_attempts')[0] == 0


def test_attempt_and_budget_events_are_append_only_and_operation_ids_are_unique(store):
    sender = seed(store, 1)
    with BatchLedger(store.db) as ledger:
        _, policy = stage(ledger)
        attempt = storage_attempt(store,ledger,policy,sender)
        event_sql = """INSERT INTO sender_attempt_events
            (operation_id,attempt_id,campaign_id,cycle_id,sender_id,run_id,event_kind,reason)
            VALUES ('attempt-event',?,?,?,?,?,'CLAIMED','fixture recorded claim')"""
        args = (attempt,ledger.campaign_id,ledger.cycle_id,sender,ledger.run_id)
        store.db.execute(event_sql,args)
        with pytest.raises(sqlite3.IntegrityError, match='UNIQUE'):
            store.db.execute(event_sql,args)
        budget_sql = """INSERT INTO sender_budget_events
            (operation_id,campaign_id,cycle_id,sender_id,event_kind,previous_allowance,new_allowance,reason)
            VALUES ('budget-event',?,?,?,'ENROLLED',0,4,'fixture explicit enrollment')"""
        store.db.execute(budget_sql,(ledger.campaign_id,ledger.cycle_id,sender))
        for table in ('sender_attempt_events','sender_budget_events','sender_legacy_baselines'):
            with pytest.raises(sqlite3.IntegrityError, match='immutable'):
                store.db.execute(f'UPDATE {table} SET sender_id=sender_id')
            with pytest.raises(sqlite3.IntegrityError, match='deleted'):
                store.db.execute(f'DELETE FROM {table}')
        with pytest.raises(sqlite3.IntegrityError, match='UNIQUE'):
            store.db.execute(budget_sql,(ledger.campaign_id,ledger.cycle_id,sender))


@pytest.mark.parametrize('day', ['2026-02-30','2026-9-21','21-09-2026','2026-09-21T00:00:00'])
def test_day_persistence_requires_an_explicit_valid_iso_business_date(store, day):
    sender = seed(store, 1)
    with BatchLedger(store.db) as ledger:
        api, policy = stage(ledger)
        with pytest.raises(ValueError):
            api.store_day_work(sender, day, policy['id'],4)
        assert store.db.fetch_one('SELECT count(*) FROM sender_day_work')[0] == 0


def test_baseline_is_not_overwritten_by_stale_import_or_new_policy_snapshot(store):
    sender = seed(store, 1)
    store.db.execute("UPDATE senders SET status='792',status_date='2000-01-01'")
    with BatchLedger(store.db) as ledger:
        stage(ledger)
        before = dict(store.db.fetch_one('SELECT * FROM sender_legacy_baselines'))
    store.sync.import_from_excel()  # blank source / old daily marker cannot rewrite history
    with BatchLedger(store.db) as ledger:
        stage(ledger, operation='next-policy')
        assert dict(store.db.fetch_one('SELECT * FROM sender_legacy_baselines')) == before
        assert store.db.fetch_one('SELECT allowed_total FROM sender_retry_budgets WHERE sender_id=?', (sender,))[0] == 0
