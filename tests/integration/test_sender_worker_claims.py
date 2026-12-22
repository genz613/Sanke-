"""3C real worker/handler/send-loop wiring with controlled browsers and SQLite."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import sqlite3
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from mail_engine.automation import batch_queue, campaign_manager, sender_worker
from mail_engine.config import config
from mail_engine.stats.batch_ledger import BatchLedger, LedgerError
from mail_engine.stats.sender_session import SenderSession
from mail_engine.stats.sender_claims import SenderClaimService
from tests.integration.test_batch_ledger import seed
from tests.integration.test_persistent_entities import store
from tests.integration.test_sender_claims import setup_service, Clock
from tests.integration.test_sender_accounting import stage
from tests.integration.test_worker_lock_lifetime import actual_run_pass, assert_locked


@pytest.fixture
def controlled(monkeypatch, store):
    observations = SimpleNamespace(created=0,launched=0,closed=0,logins=0,composed=0,
        launch_failure=None,login_result=True,blocked=False,verification=False,
        compose_result=True,close_failure=False,attempts=[],close_hook=None,launch_hook=None)
    class Browser:
        def __init__(self,**kwargs):
            observations.created += 1
            # An independent SQLite reader proves ACTIVE/start event are committed,
            # not merely visible on the worker's uncommitted connection.
            with sqlite3.connect(store.path) as conn:
                rows = conn.execute("SELECT id,started_at FROM sender_attempts WHERE state='ACTIVE'").fetchall()
                assert rows and all(row[1] for row in rows)
                assert conn.execute("SELECT count(*) FROM sender_attempt_events WHERE event_kind='STARTED'").fetchone()[0] >= observations.created
            if observations.launch_failure == 'constructor':
                raise RuntimeError('controlled browser constructor failure')
        def launch_browser(self):
            observations.launched += 1
            if observations.launch_hook:
                observations.launch_hook()
            if observations.launch_failure == 'launch':
                raise RuntimeError('controlled launch failure')
            return None if observations.launch_failure == 'no-driver' else Mock()
        def close_browser(self):
            observations.closed += 1
            if observations.close_hook:
                observations.close_hook()
            if observations.close_failure:
                raise RuntimeError('controlled browser close failure')
    class Login:
        account_blocked = False
        needs_verification = False
        def __init__(self,driver):
            self.account_blocked = observations.blocked
            self.needs_verification = observations.verification
        def outlook_login(self,email,password):
            observations.logins += 1
            return observations.login_result
    def compose(sender,*args,**kwargs):
        observations.composed += 1
        with sqlite3.connect(store.path) as conn:
            linked = conn.execute('''SELECT a.state,a.login_at,a.id FROM sender_attempt_batches m
                JOIN sender_attempts a ON a.id=m.attempt_id WHERE m.batch_id=?''',(sender._active_batch,)).fetchone()
            assert linked and linked[0] == 'ACTIVE' and linked[1] is not None
            observations.attempts.append(linked[2])
        sender._batch_ledger.prepare(sender._active_batch)
        sender._batch_ledger.arm(sender._active_batch)
        return observations.compose_result
    monkeypatch.setattr(batch_queue,'BrowserManager',Browser)
    monkeypatch.setattr(batch_queue,'time',SimpleNamespace(sleep=lambda _:None))
    monkeypatch.setattr(campaign_manager,'Login',Login)
    monkeypatch.setattr(sender_worker,'ContentManager',Mock(return_value=Mock()))
    monkeypatch.setattr(sender_worker.MailSender,'_is_driver_alive',lambda _:True)
    monkeypatch.setattr(sender_worker.MailSender,'_handle_unexpected_modal',lambda _:None)
    monkeypatch.setattr(sender_worker.MailSender,'_recover_mailbox',lambda *_:False)
    monkeypatch.setattr(sender_worker.MailSender,'_compose_and_send',compose)
    for name,value in dict(EMAILS_PER_ACCOUNT_MIN=2,EMAILS_PER_ACCOUNT_MAX=2,
                           BCC_PER_EMAIL_MIN=1,BCC_PER_EMAIL_MAX=1,EMAIL_DELAY_SECONDS=0).items():
        monkeypatch.setattr(config,name,value)
    return observations


def activated(store, ledger, sender, **kwargs):
    return setup_service(store,ledger,sender,clock=Clock(datetime.now(timezone.utc)),**kwargs)


def worker(rows, *, refill=None, max_serves=1):
    queue = batch_queue.SenderRowQueue(rows,refill=refill,max_serves=max_serves)
    return batch_queue.MultiBrowserWorker('firefox',queue,1)


def run_thread(instance):
    instance.start()
    instance.join(10)
    assert not instance.is_alive() and instance.finished.is_set()
    assert instance.queue.in_flight() == set()


def test_real_worker_commits_claim_start_login_and_batch_links_in_order(store,controlled):
    sender = seed(store,4)
    with BatchLedger(store.db) as ledger:
        activated(store,ledger,sender,target=2)
        run_thread(worker([sender]))
        row = store.db.fetch_one('SELECT * FROM sender_attempts')
        assert row['state'] == 'FINISHED' and row['outcome'] == 'TARGET_REACHED'
        assert row['login_at'] is not None
        assert store.db.fetch_one('SELECT count(*) FROM sender_attempt_batches')[0] == 2
        assert store.db.fetch_one("SELECT count(*) FROM send_batches WHERE state='CONFIRMED'")[0] == 2
        assert controlled.attempts == [row['id'],row['id']]
        assert (controlled.created,controlled.launched,controlled.closed,controlled.logins) == (1,1,1,1)
        assert not ledger.failed.is_set()


@pytest.mark.parametrize('failure',['constructor','launch','no-driver'])
def test_all_launch_failures_charge_attempts_and_later_queue_passes_cannot_exceed_four(store,controlled,failure):
    sender = seed(store,1)
    controlled.launch_failure = failure
    with BatchLedger(store.db) as ledger:
        activated(store,ledger,sender)
        run_thread(worker([sender],refill=lambda:[sender],max_serves=10))
        run_thread(worker([sender]))  # a new queue cannot grant another attempt
        assert controlled.created == 4 and controlled.logins == 0
        rows = store.db.fetch_all('SELECT state,outcome FROM sender_attempts')
        assert [tuple(row) for row in rows] == [('FINISHED','BROWSER_START_FAILED')]*4
        assert controlled.closed == (0 if failure == 'constructor' else 4)


def test_denied_claim_and_false_begin_cannot_construct_a_browser(store,controlled,monkeypatch):
    sender = seed(store,1)
    with BatchLedger(store.db) as ledger:
        service,_,_,_ = activated(store,ledger,sender,enroll=False)
        run_thread(worker([sender]))
        assert controlled.created == 0
        service.enroll_legacy_sender_budget(sender,4,operation_id='enroll',reason='explicit reviewed allowance')
        monkeypatch.setattr(type(service),'begin_attempt',lambda *_:False)
        run_thread(worker([sender]))
        assert controlled.created == 0
        assert store.db.fetch_one('SELECT state FROM sender_attempts')[0] == 'CLAIMED'


@pytest.mark.parametrize('phase',['CLAIMED','ACTIVE'])
@pytest.mark.parametrize('committed',[False,True])
def test_worker_never_launches_after_failed_claim_or_start_commit(store,controlled,monkeypatch,phase,committed):
    sender = seed(store,1)
    with pytest.raises(LedgerError):
        with BatchLedger(store.db) as ledger:
            activated(store,ledger,sender)
            get_conn = store.db.connection_manager.get_conn
            class FailCommit:
                def __init__(self,real):self.real=real
                def __getattr__(self,name):return getattr(self.real,name)
                def commit(self):
                    row=self.real.execute('SELECT state FROM sender_attempts LIMIT 1').fetchone()
                    if row and row[0] == phase:
                        if committed:self.real.commit()
                        raise sqlite3.OperationalError('controlled lost commit acknowledgement')
                    return self.real.commit()
            monkeypatch.setattr(store.db.connection_manager,'get_conn',lambda:FailCommit(get_conn()))
            run_thread(worker([sender]))
            assert ledger.failed.is_set() and controlled.created == 0
    assert controlled.logins == 0


@pytest.mark.parametrize('blocked,verification,outcome',[(False,False,'LOGIN_FAILED'),(True,False,'BLOCKED'),(False,True,'NEED_VERIFICATION')])
def test_login_outcomes_are_durable_before_worker_moves_on(store,controlled,blocked,verification,outcome):
    sender = seed(store,1)
    controlled.login_result=False
    controlled.blocked,controlled.verification=blocked,verification
    with BatchLedger(store.db) as ledger:
        activated(store,ledger,sender)
        run_thread(worker([sender]))
        row=store.db.fetch_one('SELECT * FROM sender_attempts')
        assert row['state']=='FINISHED' and row['outcome']==outcome and row['login_at'] is None
        assert controlled.closed==1 and controlled.composed==0


def test_login_persistence_failure_stops_before_any_reservation_or_send(store,controlled):
    sender=seed(store,1)
    with pytest.raises(LedgerError):
        with BatchLedger(store.db) as ledger:
            activated(store,ledger,sender)
            store.db.execute("""CREATE TRIGGER fail_login BEFORE INSERT ON sender_attempt_events
                WHEN NEW.event_kind='LOGIN_SUCCEEDED' BEGIN SELECT RAISE(ABORT,'lost login write'); END""")
            run_thread(worker([sender]))
            assert ledger.failed.is_set()
    assert controlled.created==controlled.closed==1 and controlled.composed==0
    assert store.db.fetch_one('SELECT login_at FROM sender_attempts')[0] is None
    assert store.db.fetch_one('SELECT count(*) FROM send_batches')[0]==0


def test_compatibility_status_failure_latches_stop_instead_of_becoming_login_failure(store,controlled):
    sender=seed(store,1)
    with pytest.raises(LedgerError):
        with BatchLedger(store.db) as ledger:
            activated(store,ledger,sender)
            store.db.execute("""CREATE TRIGGER fail_status BEFORE UPDATE OF status ON senders
                WHEN NEW.status='LOGGED_IN' BEGIN SELECT RAISE(ABORT,'lost compatibility write'); END""")
            run_thread(worker([sender]))
            assert ledger.failed.is_set()
    attempt=store.db.fetch_one('SELECT * FROM sender_attempts')
    assert attempt['state']=='ACTIVE' and attempt['login_at'] is not None
    assert attempt['outcome'] is None
    assert controlled.created==controlled.closed==1 and controlled.composed==0
    assert store.db.fetch_one('SELECT count(*) FROM send_batches')[0]==0


@pytest.mark.parametrize('stage,expected',[('RESERVED','REJECTED'),('PREPARED','REJECTED'),('DISPATCH_ARMED','UNCONFIRMED')])
def test_session_exception_conservatively_finalizes_outstanding_batch_before_attempt(store,controlled,monkeypatch,stage,expected):
    sender=seed(store,2)
    def crash(handler,email,row,start_round=1):
        session=handler.sender_session
        batch=session.ledger.reserve(row,1,sender_session=session)
        if stage!='RESERVED':session.ledger.prepare(batch.id)
        if stage=='DISPATCH_ARMED':session.ledger.arm(batch.id)
        raise RuntimeError('controlled lost browser session')
    monkeypatch.setattr(campaign_manager.OutlookHandler,'_perform_email_sending',crash)
    with BatchLedger(store.db) as ledger:
        activated(store,ledger,sender)
        run_thread(worker([sender]))
        assert store.db.fetch_one('SELECT state FROM send_batches')[0]==expected
        assert store.db.fetch_one('SELECT outcome FROM sender_attempts')[0]=='SESSION_FAILED'
        assert store.db.fetch_one('SELECT state FROM sender_attempts')[0]=='FINISHED'
        assert controlled.closed==1


@pytest.mark.parametrize('result,outcome',[(True,'TARGET_REACHED'),('SEND_UNCONFIRMED','CAPACITY_HELD'),('LIMIT_REACHED','DAILY_LIMIT')])
def test_typed_send_outcomes_and_browser_close_are_independent(store,controlled,result,outcome):
    sender=seed(store,3)
    controlled.compose_result=result
    controlled.close_failure=True
    with BatchLedger(store.db) as ledger:
        activated(store,ledger,sender,target=2)
        run_thread(worker([sender]))
        assert store.db.fetch_one('SELECT outcome FROM sender_attempts')[0]==outcome
        assert not ledger.failed.is_set()
        if outcome=='DAILY_LIMIT':
            assert store.db.fetch_one('SELECT gate_kind FROM sender_day_work')[0]=='DAILY_LIMIT'


def test_reservation_and_association_failure_roll_back_all_recipient_and_batch_writes(store):
    sender=seed(store,2)
    with pytest.raises(LedgerError):
        with BatchLedger(store.db) as ledger:
            service,_,_,_=activated(store,ledger,sender)
            claim=service.claim_sender(sender,request_id='claim')
            assert service.begin_attempt(claim.handle)
            session=SenderSession(service,claim.handle)
            session.login_succeeded()
            store.db.execute("""CREATE TRIGGER fail_link BEFORE INSERT ON sender_attempt_batches
                BEGIN SELECT RAISE(ABORT,'association unavailable'); END""")
            ledger.reserve(sender,2,sender_session=session)
    for table in ('send_batches','send_batch_recipients','send_batch_events','sender_attempt_batches'):
        assert store.db.fetch_one(f'SELECT count(*) FROM {table}')[0]==0
    assert all(row['status'] is None and row['reserved_batch_id'] is None for row in store.db.fetch_all('SELECT * FROM recipients'))
    assert ledger.failed.is_set()


@pytest.mark.parametrize('invalid',['absent','not-logged-in','foreign-thread','wrong-sender','terminal'])
def test_activated_reservation_rejects_missing_or_invalid_attempt_context(store,invalid):
    sender=seed(store,2)
    with pytest.raises(LedgerError):
        with BatchLedger(store.db) as ledger:
            service,_,_,_=activated(store,ledger,sender)
            if invalid=='absent':
                ledger.reserve(sender,1)
            else:
                claim=service.claim_sender(sender,request_id='claim')
                service.begin_attempt(claim.handle)
                session=SenderSession(service,claim.handle)
                if invalid!='not-logged-in':session.login_succeeded()
                if invalid=='terminal':
                    service.complete_attempt(claim.handle,'SESSION_FAILED',operation_id='done',reason='closed session')
                if invalid=='foreign-thread':
                    with ThreadPoolExecutor(max_workers=1) as pool:
                        pool.submit(ledger.reserve,sender,1,sender_session=session).result()
                else:
                    ledger.reserve(sender+1 if invalid=='wrong-sender' else sender,1,sender_session=session)
    assert ledger.failed.is_set()
    assert store.db.fetch_one('SELECT count(*) FROM send_batches')[0]==0


def test_reservation_guard_prevents_random_session_loop_exceeding_persisted_target(store,controlled,monkeypatch):
    sender=seed(store,5)
    monkeypatch.setattr(config,'EMAILS_PER_ACCOUNT_MIN',10)
    monkeypatch.setattr(config,'EMAILS_PER_ACCOUNT_MAX',10)
    with BatchLedger(store.db) as ledger:
        activated(store,ledger,sender,target=2)
        run_thread(worker([sender]))
        assert controlled.composed==2
        assert store.db.fetch_one('SELECT count(*) FROM send_batches')[0]==2
        assert store.db.fetch_one('SELECT outcome FROM sender_attempts')[0]=='TARGET_REACHED'


def test_eight_activated_workers_launch_concurrently_and_keep_campaign_lock_through_close(store,controlled):
    sender=seed(store,16)
    with BatchLedger(store.db) as ledger:
        senders=[sender]
        for index in range(7):
            senders.append(store.db.execute("INSERT INTO senders(email,folder,campaign_id) VALUES (?,'campaign-a',?)",
                (f'pool{index}@example.test',ledger.campaign_id)))
        _,policy=stage(ledger,retry_delay_seconds=0)
        service=SenderClaimService(ledger)
        service.activate_policy(policy['id'],operation_id='activate',reason='eight slot fixture',legacy_day_targets={row:2 for row in senders})
        for row in senders:
            service.enroll_legacy_sender_budget(row,4,operation_id=f'enroll-{row}',reason='explicit enrollment')
        barrier=threading.Barrier(8)
        controlled.launch_hook=lambda:barrier.wait(10)
        controlled.close_hook=lambda:assert_locked(store.path)
        workers=[]
        def factory(**kwargs):
            instance=batch_queue.MultiBrowserWorker(**kwargs)
            workers.append(instance)
            return instance
        actual_run_pass(ledger,factory,8,clock=SimpleNamespace(sleep=lambda _:None))(senders)
        assert all(instance.finished.is_set() and not instance.is_alive() for instance in workers)
        assert controlled.created==controlled.closed==8
        assert store.db.fetch_one("SELECT count(*) FROM sender_attempts WHERE state='FINISHED' AND outcome='TARGET_REACHED'")[0]==8
        assert store.db.fetch_one('SELECT count(*) FROM sender_attempt_batches')[0]==16


def test_worker_interruption_closes_browser_but_leaves_charged_attempt_for_recovery(store,controlled,monkeypatch):
    sender=seed(store,2)
    def interrupt(handler,row):
        handler.sender_session.login_succeeded()
        batch=handler.sender_session.ledger.reserve(row,1,sender_session=handler.sender_session)
        handler.sender_session.ledger.prepare(batch.id)
        handler.sender_session.ledger.arm(batch.id)
        raise KeyboardInterrupt
    monkeypatch.setattr(campaign_manager.OutlookHandler,'process_account',interrupt)
    with pytest.raises(KeyboardInterrupt):
        with BatchLedger(store.db) as ledger:
            activated(store,ledger,sender)
            instance=worker([sender])
            instance.run()  # capture an injected interrupt without an unhandled thread warning
    assert instance.finished.is_set() and not instance.queue.in_flight()
    assert controlled.closed==1 and ledger.failed.is_set()
    assert store.db.fetch_one('SELECT state FROM sender_attempts')[0]=='ACTIVE'
    assert store.db.fetch_one('SELECT state FROM send_batches')[0]=='DISPATCH_ARMED'
    with BatchLedger(store.db) as resumed:
        SenderClaimService(resumed)
        assert store.db.fetch_one('SELECT state FROM sender_attempts')[0]=='INTERRUPTED'
        assert store.db.fetch_one('SELECT state FROM send_batches')[0]=='UNCONFIRMED'
        assert store.db.fetch_one('SELECT count(*) FROM sender_attempts')[0]==1
