"""Patch 3B: real disposable SQLite, no scheduler/browser integration."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import sqlite3
import subprocess
import sys
import threading

import pytest

from mail_engine.config import config
from mail_engine.stats.batch_ledger import BatchLedger, LedgerError
from mail_engine.stats.sender_accounting import SenderAccountingStore
from mail_engine.stats.sender_claims import SenderClaimService, AttemptHandle, utc
from mail_engine.stats.sender_session import SenderSession
from tests.integration.test_batch_ledger import seed, dispatch
from tests.integration.test_persistent_entities import store, write
from tests.integration.test_sender_accounting import stage


NOW = datetime(2026,9,22,10,tzinfo=timezone.utc)


class Clock:
    def __init__(self, value=NOW):
        self.value = value

    def __call__(self):
        return self.value


def setup_service(store, ledger, sender, *, clock=None, retries=3, delay=0, cooldown=86400, target=4, enroll=True):
    clock = clock or Clock()
    api, policy = stage(ledger,retry_attempts=retries,retry_delay_seconds=delay,daily_limit_cooldown_seconds=cooldown)
    service = SenderClaimService(ledger,clock=clock)
    service.activate_policy(policy['id'],operation_id='activate',reason='explicit fixture cutover',legacy_day_targets={sender:target})
    if enroll:
        service.enroll_legacy_sender_budget(sender,1+retries,operation_id='enroll',reason='acknowledge unknown historical attempts')
    return service,api,policy,clock


def finish(service, claim, outcome='SESSION_FAILED', operation='finish'):
    assert service.begin_attempt(claim.handle)
    return service.complete_attempt(claim.handle,outcome,operation_id=operation,reason='observed account disposition')


def linked_batch(api, ledger, claim, sender, size=1):
    # 3C now enforces the same-transaction production association contract.
    service = SenderClaimService(ledger,clock=Clock())
    service.record_login(claim.handle)
    return ledger.reserve(sender,size,sender_session=SenderSession(service,claim.handle))


def test_unactivated_campaign_cannot_claim_or_automatically_grant(store):
    sender = seed(store,1)
    with BatchLedger(store.db) as ledger:
        service = SenderClaimService(ledger,clock=Clock())
        assert service.claim_sender(sender,request_id='before').disposition == 'NOT_ACTIVATED'
        assert store.db.fetch_one('SELECT count(*) FROM sender_attempts')[0] == 0
        assert store.db.fetch_one('SELECT count(*) FROM sender_budget_events')[0] == 0


def test_activation_is_idempotent_and_classifies_all_preexisting_identities(store):
    sender = seed(store,1)
    with BatchLedger(store.db) as ledger:
        service,api,policy,clock = setup_service(store,ledger,sender,enroll=False)
        first = dict(store.db.fetch_one('SELECT * FROM campaign_sender_policy_activations'))
        clock.value += timedelta(seconds=1)
        assert service.activate_policy(policy['id'],operation_id='activate',reason='explicit fixture cutover',legacy_day_targets={sender:4}) == first
        assert service.claim_sender(sender,request_id='legacy').disposition == 'REQUIRES_ENROLLMENT'
        assert store.db.fetch_one('SELECT allowed_total FROM sender_retry_budgets')[0] == 0
        assert store.db.fetch_one('SELECT count(*) FROM sender_budget_events')[0] == 0


def test_only_new_identity_after_activation_gets_one_automatic_allowance(store):
    sender = seed(store,2)
    with BatchLedger(store.db) as ledger:
        service,api,policy,_ = setup_service(store,ledger,sender,enroll=False)
        new = store.db.execute("INSERT INTO senders(email,folder,campaign_id) VALUES ('new@example.test','campaign-a',?)", (ledger.campaign_id,))
        assert service.claim_sender(new,request_id='new-before-target').disposition == 'DAY_NOT_READY'
        assert store.db.fetch_one('SELECT allowed_total FROM sender_retry_budgets WHERE sender_id=?',(new,))[0] == 4
        api.store_day_work(new,'2026-09-22',policy['id'],4)
        claim = service.claim_sender(new,request_id='new')
        finish(service,claim)
        store.db.execute('UPDATE senders SET active=0,source_present=0 WHERE id=?',(new,))
        assert service.claim_sender(new,request_id='absent').disposition == 'INACTIVE'
        store.db.execute('UPDATE senders SET source_present=1 WHERE id=?',(new,))
        service.operator_transition(new,'reactivate',operation_id='reactivate',reason='source reintroduced')
        assert service.claim_sender(new,request_id='return').disposition == 'CLAIMED'
        assert store.db.fetch_one('SELECT allowed_total FROM sender_retry_budgets WHERE sender_id=?',(new,))[0] == 4
        assert store.db.fetch_one('SELECT count(*) FROM sender_budget_events WHERE sender_id=?',(new,))[0] == 1


@pytest.mark.parametrize('retries',[0,3])
def test_committed_successes_and_launch_login_failures_share_one_finite_budget(store,retries):
    sender = seed(store,2)
    with BatchLedger(store.db) as ledger:
        service,_,_,_ = setup_service(store,ledger,sender,retries=retries)
        outcomes = ['BROWSER_START_FAILED','LOGIN_FAILED','TARGET_REACHED','SESSION_FAILED']
        for index in range(1+retries):
            claim = service.claim_sender(sender,request_id=f'claim-{index}')
            assert claim.disposition == 'CLAIMED'
            completed = finish(service,claim,outcomes[index],f'finish-{index}')
            assert completed['ordinal'] == index+1
        assert service.claim_sender(sender,request_id='fifth').disposition == 'BUDGET_EXHAUSTED'
        assert store.db.fetch_one('SELECT count(*) FROM sender_attempts')[0] == 1+retries


def test_budget_survives_restart_rollover_import_and_only_explicit_grant_reopens(store):
    sender = seed(store,2)
    clock = Clock()
    with BatchLedger(store.db) as ledger:
        service,_,policy,_ = setup_service(store,ledger,sender,clock=clock,retries=0)
        finish(service,service.claim_sender(sender,request_id='initial'))
    write(store.sp,['Email','Password','Status'],[['s@example.test','pw','']])
    store.sync.import_from_excel()
    clock.value += timedelta(days=1)
    with BatchLedger(store.db) as ledger:
        service = SenderClaimService(ledger,clock=clock)
        assert service.claim_sender(sender,request_id='next-day').disposition == 'BUDGET_EXHAUSTED'
        granted = service.grant_sender_attempts(sender,2,operation_id='grant',reason='explicit two additional attempts')
        assert service.grant_sender_attempts(sender,2,operation_id='grant',reason='explicit two additional attempts') == granted
        assert granted['previous_allowance'] == 1 and granted['new_allowance'] == 3
        assert service.claim_sender(sender,request_id='no-target').disposition == 'DAY_NOT_READY'
        SenderAccountingStore(ledger).store_day_work(sender,'2026-09-23',policy['id'],4)
        assert service.claim_sender(sender,request_id='after-grant').disposition == 'CLAIMED'
        assert store.db.fetch_one('SELECT count(*) FROM sender_attempts')[0] == 2


@pytest.mark.parametrize('same_request',[False,True])
def test_concurrent_worker_claims_have_one_committed_owner(store,same_request):
    sender = seed(store,2)
    with BatchLedger(store.db) as ledger:
        service,_,_,_ = setup_service(store,ledger,sender)
        barrier = threading.Barrier(8)
        def worker(index):
            local = SenderClaimService(ledger,clock=Clock())
            barrier.wait(timeout=10)
            result = local.claim_sender(sender,request_id='shared' if same_request else f'worker-{index}')
            if result.handle:
                replay = local.claim_sender(sender,request_id='shared' if same_request else f'worker-{index}')
                assert replay.handle is result.handle and replay.disposition == 'OWNER_REPLAY'
                assert local.begin_attempt(result.handle)
                assert not local.begin_attempt(result.handle)
            store.db.close()
            return result
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(worker,range(8)))
        assert sum(result.handle is not None for result in results) == 1
        assert store.db.fetch_one('SELECT count(*) FROM sender_attempts')[0] == 1
        assert sum(result.disposition == ('ALREADY_RECORDED' if same_request else 'IN_FLIGHT') for result in results) == 7
        assert service.recover() == 0  # never steal current-run owners


def test_forged_capability_cannot_launch_and_latches_shared_stop(store):
    sender = seed(store,1)
    with pytest.raises(LedgerError,match='another live worker'):
        with BatchLedger(store.db) as ledger:
            service,_,_,_ = setup_service(store,ledger,sender)
            claim = service.claim_sender(sender,request_id='claim')
            service.begin_attempt(AttemptHandle(claim.attempt_id))
    assert ledger.failed.is_set()
    assert store.db.fetch_one('SELECT state FROM sender_attempts')[0] == 'CLAIMED'


def test_claim_replay_after_completion_is_observation_not_launch_permission(store):
    sender = seed(store,1)
    with BatchLedger(store.db) as ledger:
        service,_,_,_ = setup_service(store,ledger,sender)
        claim = service.claim_sender(sender,request_id='claim')
        assert service.begin_attempt(claim.handle)
        assert service.record_login(claim.handle)
        assert not service.record_login(claim.handle)
        first = service.complete_attempt(claim.handle,'TARGET_REACHED',operation_id='done',reason='target observed')
        assert service.complete_attempt(claim.handle,'TARGET_REACHED',operation_id='done',reason='target observed') == first
        repeated = service.claim_sender(sender,request_id='claim')
        assert repeated.disposition == 'ALREADY_RECORDED' and repeated.handle is None
        assert store.db.fetch_one('SELECT count(*) FROM sender_attempts')[0] == 1


@pytest.mark.parametrize('field,value,expected',[
    ('active',0,'INACTIVE'),('source_present',0,'INACTIVE'),
    ('restriction','BLOCKED','BLOCKED'),('restriction','NEED_VERIFICATION','NEED_VERIFICATION'),
])
def test_independent_entity_gates_deny_without_charge(store,field,value,expected):
    sender = seed(store,1)
    with BatchLedger(store.db) as ledger:
        service,_,_,_ = setup_service(store,ledger,sender)
        store.db.execute(f'UPDATE senders SET {field}=?',(value,))
        assert service.claim_sender(sender,request_id='denied').disposition == expected
        assert store.db.fetch_one('SELECT count(*) FROM sender_attempts')[0] == 0


def test_recipient_precheck_respects_durable_history_even_if_status_is_blank(store):
    sender = seed(store,1)
    with BatchLedger(store.db) as ledger:
        batch = ledger.reserve(sender,1)
        dispatch(ledger,batch)
        ledger.record_result(batch.id,True)
        store.db.execute('UPDATE recipients SET status=NULL')
        service,_,_,_ = setup_service(store,ledger,sender)
        assert service.claim_sender(sender,request_id='no-recipients').disposition == 'NO_RECIPIENTS'
        assert store.db.fetch_one('SELECT count(*) FROM sender_attempts')[0] == 0


def test_fixed_retry_cooldown_survives_restart(store):
    sender = seed(store,1)
    clock = Clock()
    with BatchLedger(store.db) as ledger:
        service,_,_,_ = setup_service(store,ledger,sender,clock=clock,delay=60)
        completed = finish(service,service.claim_sender(sender,request_id='first'))
        assert utc(completed['next_retry_at']) == NOW + timedelta(seconds=60)
    with BatchLedger(store.db) as ledger:
        service = SenderClaimService(ledger,clock=clock)
        assert service.claim_sender(sender,request_id='early').disposition == 'COOLDOWN'
        clock.value += timedelta(seconds=60)
        assert service.claim_sender(sender,request_id='due').disposition == 'CLAIMED'


@pytest.mark.parametrize('cooldown,hours',[ (0,8.5),(86400,24) ])
def test_limit_expiry_is_later_of_business_boundary_and_cooldown(store,cooldown,hours):
    sender = seed(store,2)
    clock = Clock()
    with BatchLedger(store.db) as ledger:
        service,api,policy,_ = setup_service(store,ledger,sender,clock=clock,cooldown=cooldown)
        row = finish(service,service.claim_sender(sender,request_id='limit'),'DAILY_LIMIT')
        assert utc(row['next_retry_at']) == NOW + timedelta(hours=hours)
        clock.value = NOW + timedelta(hours=8.5)
        api.store_day_work(sender,'2026-09-23',policy['id'],4)
        result = service.claim_sender(sender,request_id='midnight')
        assert result.disposition == ('CLAIMED' if cooldown == 0 else 'COOLDOWN')


@pytest.mark.parametrize('state,occupied', [('CONFIRMED',True),('UNCONFIRMED',True),('REJECTED',False)])
def test_admission_reads_associated_daily_capacity_not_legacy_count_strings(store,state,occupied):
    sender = seed(store,3)
    with BatchLedger(store.db) as ledger:
        service,api,_,_ = setup_service(store,ledger,sender,target=1)
        claim = service.claim_sender(sender,request_id='first')
        assert service.begin_attempt(claim.handle)
        service.record_login(claim.handle)
        batch = linked_batch(api,ledger,claim,sender)
        if state != 'REJECTED':
            dispatch(ledger,batch)
        ledger.record_result(batch.id,state == 'CONFIRMED')
        service.complete_attempt(claim.handle,'SESSION_FAILED',operation_id='partial',reason='session ended')
        store.db.execute("UPDATE senders SET status='PENDING:999'")
        assert service.claim_sender(sender,request_id='next').disposition == ('DAY_CAPACITY_OCCUPIED' if occupied else 'CLAIMED')


def test_operator_clear_does_not_grant_allowance_or_erase_held_work(store):
    sender = seed(store,2)
    with BatchLedger(store.db) as ledger:
        service,api,_,_ = setup_service(store,ledger,sender,retries=0)
        claim = service.claim_sender(sender,request_id='first')
        service.begin_attempt(claim.handle)
        batch = linked_batch(api,ledger,claim,sender)
        dispatch(ledger,batch)
        ledger.record_result(batch.id,False)
        service.complete_attempt(claim.handle,'NEED_VERIFICATION',operation_id='verify-stop',reason='verification observed')
        assert service.operator_transition(sender,'verified_requeue',operation_id='manual-verified',reason='operator checked account')
        assert not service.operator_transition(sender,'verified_requeue',operation_id='manual-verified',reason='operator checked account')
        assert service.claim_sender(sender,request_id='after-verify').disposition == 'BUDGET_EXHAUSTED'
        assert store.db.fetch_one('SELECT state FROM send_batches')[0] == 'UNCONFIRMED'
        assert store.db.fetch_one('SELECT allowed_total FROM sender_retry_budgets')[0] == 1


def test_unknown_legacy_usage_gate_requires_audited_resolution_even_after_enrollment(store):
    sender = seed(store,1)
    store.db.execute("UPDATE senders SET status='L(88)',status_date=NULL")
    with BatchLedger(store.db) as ledger:
        service,_,_,_ = setup_service(store,ledger,sender)
        assert service.claim_sender(sender,request_id='held').disposition == 'LEGACY_REVIEW'
        assert service.operator_transition(sender,'resolve_legacy_gate',business_date='2026-09-22',operation_id='resolve',reason='operator reviewed daily admission')
        assert service.claim_sender(sender,request_id='resolved').disposition == 'CLAIMED'
        assert store.db.fetch_one("SELECT count(*) FROM entity_events WHERE action='sender_operator:resolve'")[0] == 1


@pytest.mark.parametrize('operation',['grant','unblock','reactivate'])
def test_operator_mutation_cannot_race_a_live_attempt(store,operation):
    sender = seed(store,1)
    with pytest.raises(LedgerError,match='no live sender attempt'):
        with BatchLedger(store.db) as ledger:
            service,_,_,_ = setup_service(store,ledger,sender)
            service.claim_sender(sender,request_id='live')
            if operation == 'grant':
                service.grant_sender_attempts(sender,1,operation_id='grant',reason='test live guard')
            else:
                service.operator_transition(sender,operation,operation_id='op',reason='test live guard')
    assert ledger.failed.is_set()
    assert store.db.fetch_one('SELECT allowed_total FROM sender_retry_budgets')[0] == 4


@pytest.mark.parametrize('after_commit',[False,True])
def test_claim_commit_failure_returns_no_capability_and_stops_run(store,monkeypatch,after_commit):
    sender = seed(store,1)
    with pytest.raises(LedgerError):
        with BatchLedger(store.db) as ledger:
            service,_,_,_ = setup_service(store,ledger,sender)
            original_get_conn = store.db.connection_manager.get_conn
            real = store.db.connection_manager.get_conn()
            class LostCommit:
                def __getattr__(self,name):
                    return getattr(real,name)
                def commit(self):
                    if after_commit:
                        real.commit()
                    raise sqlite3.OperationalError('simulated lost commit response')
            monkeypatch.setattr(store.db.connection_manager,'get_conn',lambda:LostCommit())
            service.claim_sender(sender,request_id='uncertain-claim')
    assert ledger.failed.is_set()
    assert not service.runtime.owners
    monkeypatch.setattr(store.db.connection_manager,'get_conn',original_get_conn)
    assert store.db.fetch_one('SELECT count(*) FROM sender_attempts')[0] == int(after_commit)
    with BatchLedger(store.db) as resumed:
        service = SenderClaimService(resumed,clock=Clock())
        if after_commit:
            assert service.claim_sender(sender,request_id='uncertain-claim').disposition == 'ALREADY_RECORDED'
            assert store.db.fetch_one('SELECT state FROM sender_attempts')[0] == 'INTERRUPTED'
        else:
            assert service.claim_sender(sender,request_id='uncertain-claim').disposition == 'CLAIMED'


@pytest.mark.parametrize('cut',['CLAIMED','ACTIVE','LOGIN','RESERVED','DISPATCH_ARMED','CONFIRMED','LIMIT'])
def test_abrupt_process_exit_recovers_attempts_after_frozen_batch_recovery(store,cut):
    sender = seed(store,2)
    script = '''
import os,sys
from datetime import datetime,timezone
from mail_engine.config import config
config.DB_PATH,config.ACTIVE_FOLDER=sys.argv[1:3]
from mail_engine.stats import DatabaseManager
from mail_engine.stats.batch_ledger import BatchLedger
from mail_engine.stats.sender_claims import SenderClaimService
from mail_engine.stats.sender_session import SenderSession
from mail_engine.stats.sender_accounting import SenderAccountingStore,SenderPolicy
db=DatabaseManager()
sender=int(sys.argv[3]); cut=sys.argv[4]
with BatchLedger(db) as ledger:
    api=SenderAccountingStore(ledger)
    policy=api.stage_policy(SenderPolicy('UTC',60,86400),operation_id='policy',reason='crash test')
    service=SenderClaimService(ledger)
    service.activate_policy(policy['id'],operation_id='activate',reason='crash test',legacy_day_targets={sender:4})
    service.enroll_legacy_sender_budget(sender,4,operation_id='enroll',reason='unknown history acknowledged')
    claim=service.claim_sender(sender,request_id='crashed-claim')
    if cut!='CLAIMED': service.begin_attempt(claim.handle)
    if cut not in ('CLAIMED','ACTIVE'): service.record_login(claim.handle)
    if cut in ('RESERVED','DISPATCH_ARMED','CONFIRMED','LIMIT'):
        batch=ledger.reserve(sender,1,sender_session=SenderSession(service,claim.handle))
        if cut!='RESERVED':
            ledger.prepare(batch.id); ledger.arm(batch.id)
        if cut=='CONFIRMED': ledger.record_result(batch.id,True)
        if cut=='LIMIT': ledger.record_result(batch.id,'LIMIT_REACHED')
    os._exit(73)
'''
    result = subprocess.run([sys.executable,'-B','-c',script,str(store.path),config.ACTIVE_FOLDER,str(sender),cut],capture_output=True,text=True)
    assert result.returncode == 73,result.stderr
    with BatchLedger(store.db) as ledger:
        service = SenderClaimService(ledger)
        attempt = store.db.fetch_one('SELECT * FROM sender_attempts')
        assert attempt['state'] == attempt['outcome'] == 'INTERRUPTED'
        assert service.recover() == 0
        assert service.claim_sender(sender,request_id='crashed-claim').handle is None
        assert store.db.fetch_one('SELECT count(*) FROM sender_attempts')[0] == 1
        assert store.db.fetch_one("SELECT count(*) FROM sender_attempt_events WHERE event_kind='RECOVERED'")[0] == 1
        if cut in ('RESERVED','DISPATCH_ARMED','CONFIRMED','LIMIT'):
            expected = {'RESERVED':'REJECTED','DISPATCH_ARMED':'UNCONFIRMED','CONFIRMED':'CONFIRMED','LIMIT':'REJECTED'}[cut]
            assert store.db.fetch_one('SELECT state FROM send_batches')[0] == expected
        if cut == 'LIMIT':
            gate = store.db.fetch_one('SELECT * FROM sender_day_work')
            assert gate['gate_kind'] == 'DAILY_LIMIT'
            assert utc(gate['gate_until_utc']) > datetime.now(timezone.utc)
        assert service.claim_sender(sender,request_id='early-retry').disposition == 'COOLDOWN'


def test_activation_recaptures_identity_added_after_policy_staging(store):
    sender = seed(store,1)
    with BatchLedger(store.db) as ledger:
        _,policy = stage(ledger)
        added = store.db.execute("INSERT INTO senders(email,folder,campaign_id,active,source_present) VALUES ('later@example.test','campaign-a',?,0,0)",(ledger.campaign_id,))
        service = SenderClaimService(ledger,clock=Clock())
        service.activate_policy(policy['id'],operation_id='activate',reason='review all preexisting identities',legacy_day_targets={sender:4,added:3})
        assert store.db.fetch_one('SELECT coverage FROM sender_legacy_baselines WHERE sender_id=?',(added,))[0] == 'HISTORICAL_ATTEMPTS_UNKNOWN'
        store.db.execute('UPDATE senders SET source_present=1 WHERE id=?',(added,))
        service.operator_transition(added,'reactivate',operation_id='reintroduce',reason='source now present')
        assert service.claim_sender(added,request_id='reintroduced').disposition == 'REQUIRES_ENROLLMENT'
        assert store.db.fetch_one('SELECT allowed_total FROM sender_retry_budgets WHERE sender_id=?',(added,))[0] == 0


def test_activation_failure_rolls_back_boundary_membership_and_targets(store):
    sender = seed(store,1)
    with pytest.raises(LedgerError):
        with BatchLedger(store.db) as ledger:
            _,policy = stage(ledger)
            added = store.db.execute("INSERT INTO senders(email,folder,campaign_id) VALUES ('later@example.test','campaign-a',?)",(ledger.campaign_id,))
            service = SenderClaimService(ledger,clock=Clock())
            store.db.execute("""CREATE TRIGGER fail_activation BEFORE INSERT ON campaign_sender_policy_activations
                BEGIN SELECT RAISE(ABORT,'activation persistence failure'); END""")
            service.activate_policy(policy['id'],operation_id='activate',reason='atomic activation',legacy_day_targets={sender:4,added:4})
    assert ledger.failed.is_set()
    for table in ('campaign_sender_policy_activations','sender_day_work'):
        assert store.db.fetch_one(f'SELECT count(*) FROM {table}')[0] == 0
    assert store.db.fetch_one('SELECT count(*) FROM sender_legacy_baselines WHERE sender_id=?',(added,))[0] == 0
    assert store.db.fetch_one('SELECT count(*) FROM sender_retry_budgets WHERE sender_id=?',(added,))[0] == 0


def test_legacy_unknown_gate_cannot_be_weakened_by_an_expired_existing_gate(store):
    sender = seed(store,1)
    store.db.execute("UPDATE senders SET status='792',status_date=NULL")
    with BatchLedger(store.db) as ledger:
        api,policy = stage(ledger)
        api.store_day_work(sender,'2026-09-22',policy['id'],4)
        store.db.execute("UPDATE sender_day_work SET gate_kind='DAILY_LIMIT',gate_reason='old limit',gate_until_utc='2026-09-21T00:00:00.000Z'")
        service = SenderClaimService(ledger,clock=Clock())
        service.activate_policy(policy['id'],operation_id='activate',reason='legacy review',legacy_day_targets={sender:4})
        service.enroll_legacy_sender_budget(sender,4,operation_id='enroll',reason='prospective allowance')
        assert service.claim_sender(sender,request_id='held').disposition == 'LEGACY_REVIEW'
        assert store.db.fetch_one('SELECT gate_until_utc FROM sender_day_work')[0] is None


@pytest.mark.parametrize('operation',['grant','login','read'])
def test_authoritative_failure_latches_stop_and_keeps_transactional_facts(store,monkeypatch,operation):
    sender = seed(store,1)
    with pytest.raises(LedgerError):
        with BatchLedger(store.db) as ledger:
            service,_,_,_ = setup_service(store,ledger,sender)
            if operation == 'grant':
                store.db.execute("""CREATE TRIGGER fail_grant BEFORE INSERT ON sender_budget_events
                    WHEN NEW.event_kind='ALLOWANCE_GRANTED' BEGIN SELECT RAISE(ABORT,'audit unavailable'); END""")
                service.grant_sender_attempts(sender,2,operation_id='grant',reason='audit must commit with allowance')
            elif operation == 'login':
                claim = service.claim_sender(sender,request_id='claim')
                service.begin_attempt(claim.handle)
                store.db.execute("""CREATE TRIGGER fail_login BEFORE INSERT ON sender_attempt_events
                    WHEN NEW.event_kind='LOGIN_SUCCEEDED' BEGIN SELECT RAISE(ABORT,'audit unavailable'); END""")
                service.record_login(claim.handle)
            else:
                real = store.db.connection_manager.get_conn()
                original = store.db.connection_manager.get_conn
                class FailedRead:
                    def __getattr__(self,name):
                        return getattr(real,name)
                    def execute(self,sql,args=()):
                        if sql.startswith('SELECT * FROM senders'):
                            raise sqlite3.OperationalError('authoritative sender read unavailable')
                        return real.execute(sql,args)
                monkeypatch.setattr(store.db.connection_manager,'get_conn',lambda:FailedRead())
                try:
                    service.claim_sender(sender,request_id='read-failure')
                finally:
                    monkeypatch.setattr(store.db.connection_manager,'get_conn',original)
    assert ledger.failed.is_set()
    assert store.db.fetch_one('SELECT allowed_total FROM sender_retry_budgets')[0] == 4
    assert store.db.fetch_one('SELECT count(*) FROM sender_attempts WHERE login_at IS NOT NULL')[0] == 0
    assert store.db.fetch_one('SELECT count(*) FROM sender_attempts')[0] == int(operation == 'login')


def test_budget_operation_payload_conflict_does_not_grant_twice(store):
    sender = seed(store,1)
    with pytest.raises(LedgerError,match='operation ID conflicts'):
        with BatchLedger(store.db) as ledger:
            service,_,_,_ = setup_service(store,ledger,sender)
            service.grant_sender_attempts(sender,1,operation_id='grant',reason='one extra')
            service.grant_sender_attempts(sender,2,operation_id='grant',reason='one extra')
    assert store.db.fetch_one('SELECT allowed_total FROM sender_retry_budgets')[0] == 5
    assert store.db.fetch_one("SELECT count(*) FROM sender_budget_events WHERE event_kind='ALLOWANCE_GRANTED'")[0] == 1


def test_claim_request_cannot_be_reused_for_another_sender(store):
    sender = seed(store,1)
    with pytest.raises(LedgerError,match='different sender budget'):
        with BatchLedger(store.db) as ledger:
            service,_,_,_ = setup_service(store,ledger,sender)
            service.claim_sender(sender,request_id='claim')
            other = store.db.execute("INSERT INTO senders(email,folder,campaign_id) VALUES ('other@example.test','campaign-a',?)",(ledger.campaign_id,))
            service.claim_sender(other,request_id='claim')
    assert store.db.fetch_one('SELECT count(*) FROM sender_attempts')[0] == 1


def test_recovery_failure_blocks_new_claims_without_rewriting_attempt_history(store):
    sender = seed(store,1)
    with BatchLedger(store.db) as ledger:
        service,_,_,_ = setup_service(store,ledger,sender)
        service.claim_sender(sender,request_id='unfinished')
    store.db.execute("""CREATE TRIGGER fail_recovery BEFORE INSERT ON sender_attempt_events
        WHEN NEW.event_kind='RECOVERED' BEGIN SELECT RAISE(ABORT,'recovery audit unavailable'); END""")
    with pytest.raises(LedgerError):
        with BatchLedger(store.db) as resumed:
            SenderClaimService(resumed,clock=Clock())
    assert resumed.failed.is_set()
    assert store.db.fetch_one('SELECT state FROM sender_attempts')[0] == 'CLAIMED'
    assert store.db.fetch_one("SELECT count(*) FROM sender_attempt_events WHERE event_kind='RECOVERED'")[0] == 0


def test_other_campaign_sender_is_rejected_even_when_email_matches(store):
    from mail_engine.stats.campaigns import ensure_campaign
    sender = seed(store,1)
    with pytest.raises(LedgerError,match='owned campaign'):
        with BatchLedger(store.db) as ledger:
            service,_,_,_ = setup_service(store,ledger,sender)
            campaign = ensure_campaign(store.db.connection_manager.get_conn(),'other')
            other = store.db.execute("INSERT INTO senders(email,folder,campaign_id) VALUES ('s@example.test','other',?)",(campaign,))
            service.claim_sender(other,request_id='wrong-campaign')
    assert store.db.fetch_one('SELECT count(*) FROM sender_attempts')[0] == 0
