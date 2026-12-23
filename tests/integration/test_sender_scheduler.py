"""3E scheduling from durable facts, with real SQLite and controlled browsers."""

import ast
import inspect
import logging
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from mail_engine import cli
from mail_engine.automation import batch_queue
from mail_engine.automation.sender_scheduler import DurableSenderQueue, requeue_verified
from mail_engine.config import config
from mail_engine.stats.batch_ledger import BatchLedger, LedgerError
from mail_engine.stats.sender_claims import SenderClaimService
from mail_engine.stats.sender_day import SenderDayAccounting
from tests.integration.test_batch_ledger import seed
from tests.integration.test_persistent_entities import store
from tests.integration.test_sender_claims import Clock, setup_service, finish
from tests.integration.test_sender_daily_accounting import session_for, batch_result
from tests.integration.test_sender_worker_claims import controlled, run_thread
from tests.integration.test_worker_lock_lifetime import actual_run_pass, assert_locked


def setup(store, ledger, sender, monkeypatch, **values):
    service,_,_,clock=setup_service(store,ledger,sender,clock=Clock(datetime.now(timezone.utc).replace(microsecond=0)),**values)
    monkeypatch.setattr('mail_engine.stats.sender_session.active_claim_service',lambda _:service)
    return service,clock


def run_queue(queue):
    run_thread(batch_queue.MultiBrowserWorker('firefox',queue,1))


def folder_work(ledger, store, *, verified=False):
    """Run the actual nested CLI orchestration; forbid all legacy candidate APIs."""
    tree=ast.parse(inspect.getsource(cli.run_cli))
    node=next(n for n in ast.walk(tree) if isinstance(n,ast.FunctionDef) and n.name=='process_folder_work')
    manager=Mock()
    for name in ('get_available_rows','get_pending_rows','get_deferred_retry_rows','requeue_verified_senders'):
        getattr(manager,name).side_effect=AssertionError('activated CLI used legacy '+name)
    for kind in ('used','failed','blocked','not_logined','need_verification','limit_reached'):
        getattr(manager,'get_'+kind+'_accounts').return_value=[]
    sync=Mock()
    sync.export_to_excel.side_effect=store.sync.export_to_excel
    legacy_queue=Mock(side_effect=AssertionError('activated CLI constructed a retry-bearing legacy queue'))
    namespace=dict(SyncManager=lambda:sync,SenderManager=lambda:manager,retry_verified=verified,campaign=None,
        config=config,time=SimpleNamespace(time=time.time,sleep=lambda _:None),random=cli.random,logging=logging,
        MultiBrowserWorker=batch_queue.MultiBrowserWorker,SenderRowQueue=legacy_queue,
        DatabaseManager=lambda:store.db,RecipientManager=lambda:Mock(get_used_count=lambda:0),
        _defer_worker_interrupts=cli._defer_worker_interrupts,_start_campaign_worker=cli._start_campaign_worker,
        _join_campaign_workers=cli._join_campaign_workers)
    exec(compile(ast.Module(body=[node],type_ignores=[]),cli.__file__,'exec'),namespace)
    namespace['process_folder_work']('campaign-a',time.time(),ledger)
    legacy_queue.assert_not_called()
    return manager,sync


@pytest.mark.parametrize('status',['792','L(88)','R(98)','USED','FAILED','PENDING:999;LEGACY_UNKNOWN;KNOWN:42;RAW:792'])
def test_activated_cli_ignores_display_strings_and_all_legacy_pass_counters(store,controlled,monkeypatch,status):
    sender=seed(store,4)
    monkeypatch.setattr(config,'PARALLEL_INSTANCES',1)
    monkeypatch.setattr(config,'RETRY_ATTEMPTS',99)
    with BatchLedger(store.db) as ledger:
        setup(store,ledger,sender,monkeypatch,target=2)
        store.db.execute('UPDATE senders SET status=? WHERE id=?',(status,sender))
        manager,_=folder_work(ledger,store)
        assert controlled.created==controlled.closed==1 and controlled.composed==2
        assert store.db.fetch_one('SELECT count(*) FROM sender_attempts')[0]==1
        manager.get_available_rows.assert_not_called()
        manager.get_pending_rows.assert_not_called()
        manager.get_deferred_retry_rows.assert_not_called()


@pytest.mark.parametrize('retries,setting',[(3,0),(3,99),(0,99)])
def test_one_queue_uses_snapshotted_allowance_across_launch_failures_not_config_retry_loops(store,controlled,monkeypatch,retries,setting):
    sender=seed(store,1)
    controlled.launch_failure='launch'
    monkeypatch.setattr(config,'PARALLEL_INSTANCES',1)
    monkeypatch.setattr(config,'RETRY_ATTEMPTS',setting)
    with BatchLedger(store.db) as ledger:
        service,_=setup(store,ledger,sender,monkeypatch,retries=retries,delay=0)
        folder_work(ledger,store)
        assert controlled.created==controlled.closed==retries+1
        assert store.db.fetch_one('SELECT count(*) FROM sender_attempts')[0]==retries+1
        assert len(DurableSenderQueue(service))==0
        run_queue(DurableSenderQueue(service))
        assert controlled.created==retries+1


def test_cooldown_wait_has_no_browser_no_busy_database_poll_and_uses_earliest_due(store,monkeypatch):
    sender=seed(store,2)
    with BatchLedger(store.db) as ledger:
        service,clock=setup(store,ledger,sender,monkeypatch,delay=60)
        finish(service,service.claim_sender(sender,request_id='failed'))
        queue=DurableSenderQueue(service)
        assert len(queue)==1 and queue.next_row() is None
        scan=Mock(wraps=queue._scan)
        monkeypatch.setattr(queue,'_scan',scan)
        waits=[]
        def advance(delay):
            waits.append(delay)
            clock.value+=timedelta(seconds=20)
            return False
        monkeypatch.setattr(queue._changed,'wait',advance)
        assert queue.wait_for_row()==sender
        assert len(waits)==3 and scan.call_count==2
        assert store.db.fetch_one('SELECT count(*) FROM sender_attempts')[0]==1
        queue.release(sender)


def test_future_only_queue_is_interruptible_and_preserves_campaign_lock(store,monkeypatch):
    sender=seed(store,2)
    with BatchLedger(store.db) as ledger:
        service,_=setup(store,ledger,sender,monkeypatch,delay=3600)
        finish(service,service.claim_sender(sender,request_id='failed'))
        queue=DurableSenderQueue(service)
        stop=threading.Event()
        waiting=threading.Event()
        original_wait=queue._changed.wait
        def entered(delay):
            waiting.set()
            return original_wait(delay)
        monkeypatch.setattr(queue._changed,'wait',entered)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future=pool.submit(queue.wait_for_row,stop)
            assert waiting.wait(3)
            assert_locked(store.path)
            stop.set()
            assert future.result(timeout=2) is None
        assert store.db.fetch_one('SELECT count(*) FROM sender_attempts')[0]==1


def test_durable_wait_releases_browser_before_next_due_attempt(store,controlled,monkeypatch):
    sender=seed(store,1)
    controlled.launch_failure='no-driver'
    with BatchLedger(store.db) as ledger:
        service,clock=setup(store,ledger,sender,monkeypatch,retries=1,delay=30)
        queue=DurableSenderQueue(service)
        observations=[]
        def advance(delay):
            observations.append((controlled.created,controlled.closed))
            clock.value+=timedelta(seconds=30)
            return False
        monkeypatch.setattr(queue._changed,'wait',advance)
        run_queue(queue)
        assert observations==[(1,1)]
        assert controlled.created==controlled.closed==2


@pytest.mark.parametrize('gate',['unenrolled','inactive','source-absent','BLOCKED','NEED_VERIFICATION','capacity','held','legacy-gate'])
def test_typed_gates_do_not_launch_or_charge_even_with_pending_display(store,controlled,monkeypatch,gate):
    sender=seed(store,4)
    with BatchLedger(store.db) as ledger:
        service,_=setup(store,ledger,sender,monkeypatch,target=1,enroll=gate!='unenrolled')
        if gate=='inactive':store.db.execute('UPDATE senders SET active=0 WHERE id=?',(sender,))
        elif gate=='source-absent':store.db.execute('UPDATE senders SET source_present=0 WHERE id=?',(sender,))
        elif gate in ('BLOCKED','NEED_VERIFICATION'):store.db.execute('UPDATE senders SET restriction=? WHERE id=?',(gate,sender))
        elif gate in ('capacity','held'):
            session=session_for(service,sender)
            batch_result(session,1,True if gate=='capacity' else 'SEND_UNCONFIRMED')
            session.loop_completed()
            session.finish()
        elif gate=='legacy-gate':
            store.db.execute("UPDATE sender_day_work SET gate_kind='LEGACY_REVIEW',gate_reason='needs operator review' WHERE sender_id=?",(sender,))
        before=store.db.fetch_one('SELECT count(*) FROM sender_attempts')[0]
        store.db.execute("UPDATE senders SET status='PENDING:0' WHERE id=?",(sender,))
        run_queue(DurableSenderQueue(service))
        assert controlled.created==0
        assert store.db.fetch_one('SELECT count(*) FROM sender_attempts')[0]==before


def test_new_post_activation_identity_with_numeric_display_is_proposed_and_enrolled_once(store,controlled,monkeypatch):
    sender=seed(store,4)
    with BatchLedger(store.db) as ledger:
        service,_=setup(store,ledger,sender,monkeypatch,enroll=False)
        new=store.db.execute("INSERT INTO senders(email,password,folder,campaign_id,status) VALUES ('new@example.test','pw','campaign-a',?,'792')",(ledger.campaign_id,))
        run_queue(DurableSenderQueue(service))
        assert controlled.created==1 and controlled.composed==2
        assert store.db.fetch_one('SELECT sender_id FROM sender_attempts')[0]==new
        assert SenderDayAccounting(service).campaign_facts(new)['remaining_attempts']==3


def test_scheduler_read_failure_latches_stop_instead_of_returning_empty_work(store,monkeypatch):
    sender=seed(store,2)
    with pytest.raises(LedgerError):
        with BatchLedger(store.db) as ledger:
            service,_=setup(store,ledger,sender,monkeypatch)
            getter=store.db.connection_manager.get_conn
            class FailRead:
                def __init__(self,real):self.real=real
                def __getattr__(self,name):return getattr(self.real,name)
                def execute(self,sql,args=()):
                    if 'SELECT s.id,s.original_row' in sql:raise sqlite3.OperationalError('lost scheduler read')
                    return self.real.execute(sql,args)
            monkeypatch.setattr(store.db.connection_manager,'get_conn',lambda:FailRead(getter()))
            DurableSenderQueue(service).next_row()
    assert ledger.failed.is_set()


def test_proposal_is_not_authority_if_restriction_changes_before_claim(store,controlled,monkeypatch):
    sender=seed(store,4)
    with BatchLedger(store.db) as ledger:
        service,_=setup(store,ledger,sender,monkeypatch)
        queue=DurableSenderQueue(service)
        first=queue.next_row()
        store.db.execute("UPDATE senders SET restriction='BLOCKED' WHERE id=?",(sender,))
        instance=batch_queue.MultiBrowserWorker('firefox',queue,1,initial_row=first)
        run_thread(instance)
        assert controlled.created==0 and not queue.in_flight()
        assert store.db.fetch_one('SELECT count(*) FROM sender_attempts')[0]==0


def test_eight_slots_share_durable_queue_and_do_not_relaunch_completed_senders(store,controlled,monkeypatch):
    sender=seed(store,16)
    with BatchLedger(store.db) as ledger:
        service,_=setup(store,ledger,sender,monkeypatch,target=2)
        for i in range(7):
            store.db.execute("INSERT INTO senders(email,password,folder,campaign_id) VALUES (?,'pw','campaign-a',?)",(f'new{i}@example.test',ledger.campaign_id))
        queue=DurableSenderQueue(service)
        barrier=threading.Barrier(8)
        controlled.launch_hook=lambda:barrier.wait(10)
        controlled.close_hook=lambda:assert_locked(store.path)
        actual_run_pass(ledger,batch_queue.MultiBrowserWorker,8,clock=SimpleNamespace(sleep=lambda _:None))(queue)
        assert controlled.created==controlled.closed==8 and controlled.composed==16
        assert not queue.in_flight() and len(queue)==0
        assert store.db.fetch_one('SELECT count(*) FROM sender_attempts')[0]==8


def test_verified_requeue_is_audited_scope_and_never_grants_exhausted_sender(store,controlled,monkeypatch):
    sender=seed(store,4)
    with BatchLedger(store.db) as ledger:
        service,_=setup(store,ledger,sender,monkeypatch,retries=0)
        finish(service,service.claim_sender(sender,request_id='spent'))
        other=store.db.execute("INSERT INTO senders(email,folder,campaign_id) VALUES ('other@example.test','campaign-a',?)",(ledger.campaign_id,))
        store.db.execute("UPDATE senders SET restriction='NEED_VERIFICATION' WHERE id=?",(sender,))
        scope=requeue_verified(service)
        assert scope==[sender]
        run_queue(DurableSenderQueue(service,scope=scope))
        assert controlled.created==0
        assert store.db.fetch_one('SELECT count(*) FROM sender_budget_events')[0]==1
        assert store.db.fetch_one("SELECT count(*) FROM entity_events WHERE action LIKE 'sender_operator:%'")[0]==1
        assert store.db.fetch_one('SELECT count(*) FROM sender_attempts WHERE sender_id=?',(other,))[0]==0


def test_restart_new_day_and_config_changes_cannot_reopen_exhausted_budget(store,controlled,monkeypatch):
    sender=seed(store,2)
    controlled.launch_failure='launch'
    with BatchLedger(store.db) as ledger:
        service,clock=setup(store,ledger,sender,monkeypatch,delay=0)
        run_queue(DurableSenderQueue(service))
        assert controlled.created==4
    clock.value+=timedelta(days=1)
    monkeypatch.setattr(config,'RETRY_ATTEMPTS',99)
    with BatchLedger(store.db) as ledger:
        service=SenderClaimService(ledger,clock=clock)
        monkeypatch.setattr('mail_engine.stats.sender_session.active_claim_service',lambda _:service)
        run_queue(DurableSenderQueue(service))
        assert controlled.created==4 and len(DurableSenderQueue(service))==0
        assert store.db.fetch_one('SELECT count(*) FROM sender_attempts')[0]==4


def test_daily_gate_waits_for_later_of_all_expiries_across_work_dates(store,monkeypatch):
    from mail_engine.stats.sender_claims import stamp
    sender=seed(store,2)
    with BatchLedger(store.db) as ledger:
        service,clock=setup(store,ledger,sender,monkeypatch,delay=60)
        finish(service,service.claim_sender(sender,request_id='failed'))
        expiry=clock.value+timedelta(days=1,hours=1)
        store.db.execute("UPDATE sender_day_work SET gate_kind='DAILY_LIMIT',gate_reason='observed limit',gate_until_utc=? WHERE sender_id=?",
                         (stamp(expiry),sender))
        queue=DurableSenderQueue(service)
        with queue._changed:
            ready,due,count=queue._scan()
        assert ready==[] and due==expiry and count==1
        clock.value+=timedelta(days=1)
        assert queue.next_row() is None
        clock.value=expiry
        assert queue.next_row()==sender
        queue.release(sender)
        assert store.db.fetch_one('SELECT count(*) FROM sender_attempts')[0]==1


def test_idle_slot_waits_for_inflight_reservation_to_reject_then_reuses_available_work(store,monkeypatch):
    sender=seed(store,1)
    with BatchLedger(store.db) as ledger:
        service,_=setup(store,ledger,sender,monkeypatch)
        queue=DurableSenderQueue(service)
        assert queue.next_row()==sender
        session=session_for(service,sender)
        reserved=ledger.reserve(sender,1,sender_session=session)
        entered=threading.Event()
        original_wait=queue._changed.wait
        def wait(delay):
            entered.set()
            return original_wait(delay)
        monkeypatch.setattr(queue._changed,'wait',wait)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future=pool.submit(queue.wait_for_row)
            assert entered.wait(3) and not future.done()
            ledger.record_result(reserved.id,False)
            session.stop('SESSION_FAILED')
            session.finish()
            queue.release(sender)
            assert future.result(timeout=3)==sender
            queue.release(sender)
        assert len(queue)==1  # rejected work has not satisfied the daily target


def test_recipient_drain_finishes_without_waiting_for_future_retry_or_consuming_attempt(store,monkeypatch):
    sender=seed(store,1)
    with BatchLedger(store.db) as ledger:
        service,_=setup(store,ledger,sender,monkeypatch,delay=86400)
        finish(service,service.claim_sender(sender,request_id='failed'))
        store.db.execute("UPDATE recipients SET status='SEND_UNCONFIRMED'")
        queue=DurableSenderQueue(service)
        monkeypatch.setattr(queue._changed,'wait',Mock(side_effect=AssertionError('drained campaign waited')))
        assert queue.wait_for_row() is None and len(queue)==0
        assert store.db.fetch_one('SELECT count(*) FROM sender_attempts')[0]==1


def test_real_cli_verified_scope_never_includes_unrelated_eligible_sender(store,controlled,monkeypatch):
    sender=seed(store,6)
    monkeypatch.setattr(config,'PARALLEL_INSTANCES',2)
    monkeypatch.setattr(config,'STAGGER_DELAY_MIN',0)
    monkeypatch.setattr(config,'STAGGER_DELAY_MAX',0)
    with BatchLedger(store.db) as ledger:
        service,_=setup(store,ledger,sender,monkeypatch,target=2)
        other=store.db.execute("INSERT INTO senders(email,password,folder,campaign_id) VALUES ('other@example.test','pw','campaign-a',?)",(ledger.campaign_id,))
        store.db.execute("UPDATE senders SET restriction='NEED_VERIFICATION' WHERE id=?",(sender,))
        folder_work(ledger,store,verified=True)
        assert controlled.created==1
        assert store.db.fetch_one('SELECT sender_id FROM sender_attempts')[0]==sender
        assert store.db.fetch_one('SELECT count(*) FROM sender_attempts WHERE sender_id=?',(other,))[0]==0
        assert service.claim_sender(other,request_id='still-eligible').disposition=='DAY_NOT_READY'


def test_two_due_times_select_earliest_and_do_not_starve_unattempted_sender(store,monkeypatch):
    sender=seed(store,2)
    with BatchLedger(store.db) as ledger:
        service,clock=setup(store,ledger,sender,monkeypatch,delay=60)
        finish(service,service.claim_sender(sender,request_id='first'))
        other=store.db.execute("INSERT INTO senders(email,folder,campaign_id) VALUES ('other@example.test','campaign-a',?)",(ledger.campaign_id,))
        SenderDayAccounting(service).ensure_target(other)
        clock.value+=timedelta(seconds=10)
        finish(service,service.claim_sender(other,request_id='second'),operation='second-finish')
        queue=DurableSenderQueue(service)
        with queue._changed:
            assert queue._scan()[1]==clock.value+timedelta(seconds=50)
        clock.value+=timedelta(seconds=50)
        assert queue.next_row()==sender
        assert queue.next_row() is None
        queue.release(sender)


def test_current_run_owned_attempt_cannot_be_stolen_by_another_queue(store,controlled,monkeypatch):
    sender=seed(store,2)
    with BatchLedger(store.db) as ledger:
        service,_=setup(store,ledger,sender,monkeypatch)
        claim=service.claim_sender(sender,request_id='owned')
        assert claim.handle is not None
        queue=DurableSenderQueue(service)
        assert queue.next_row() is None and queue.wait_for_row() is None
        run_queue(queue)
        assert controlled.created==0
        assert store.db.fetch_one('SELECT state FROM sender_attempts')[0]=='CLAIMED'
