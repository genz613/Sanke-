"""3D: persisted targets, resume and export using disposable SQLite and fake UI."""

import csv
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest

from mail_engine.automation import batch_queue, sender_worker
from mail_engine.config import config
from mail_engine.stats import DatabaseManager
from mail_engine.stats.batch_ledger import BatchLedger, LedgerError
from mail_engine.stats.sender_claims import SenderClaimService
from mail_engine.stats.sender_day import SenderDayAccounting, compatibility_status
from mail_engine.stats.sender_session import SenderSession
from tests.integration.test_batch_ledger import seed, dispatch
from tests.integration.test_persistent_entities import store, write
from tests.integration.test_sender_claims import setup_service, Clock
from tests.integration.test_sender_worker_claims import controlled, run_thread, worker


def session_for(service, sender, request='claim'):
    claim = service.claim_sender(sender, request_id=request)
    assert claim.handle is not None, claim.disposition
    assert service.begin_attempt(claim.handle)
    session = SenderSession(service, claim.handle)
    session.login_succeeded()
    return session


def batch_result(session, size, result=True, *, armed=True):
    ledger = session.ledger
    batch = ledger.reserve(session.sender_id, size, sender_session=session)
    if armed:
        dispatch(ledger, batch)
    ledger.record_result(batch.id, result)
    return batch


def day_after_activation(store, ledger, sender, target=2):
    service, _, _, clock = setup_service(store, ledger, sender, target=target)
    clock.value += timedelta(days=1)
    accounting = SenderDayAccounting(service, draw=lambda *_: target)
    accounting.ensure_target(sender)
    return service, accounting, clock


def test_concurrent_day_creation_draws_once_and_reuses_target_after_restart_and_config_change(store,monkeypatch):
    sender = seed(store,8)
    monkeypatch.setattr(config,'EMAILS_PER_ACCOUNT_MIN',3)
    monkeypatch.setattr(config,'EMAILS_PER_ACCOUNT_MAX',6)
    draw = Mock(return_value=5)
    with BatchLedger(store.db) as ledger:
        service,_,_,clock = setup_service(store,ledger,sender)
        clock.value += timedelta(days=1)
        accounting = SenderDayAccounting(service,draw=draw)
        with ThreadPoolExecutor(max_workers=8) as pool:
            rows = list(pool.map(accounting.ensure_target,[sender]*8))
        assert all(row==rows[0] for row in rows)
        assert rows[0]['target_messages']==5 and draw.call_count==1
        assert store.db.fetch_one('SELECT count(*) FROM sender_attempts')[0]==0
    DatabaseManager.reset_instance()
    store.db = DatabaseManager()
    monkeypatch.setattr(config,'EMAILS_PER_ACCOUNT_MIN',99)
    monkeypatch.setattr(config,'EMAILS_PER_ACCOUNT_MAX',99)
    with BatchLedger(store.db) as ledger:
        service=SenderClaimService(ledger,clock=clock)
        assert SenderDayAccounting(service,draw=draw).ensure_target(sender)==rows[0]
        assert draw.call_count==1


@pytest.mark.parametrize('committed',[False,True])
def test_failed_target_commit_stops_before_browser_and_resume_never_redraws_committed_target(store,controlled,monkeypatch,committed):
    sender=seed(store,2)
    clock=Clock()
    with pytest.raises(LedgerError):
        with BatchLedger(store.db) as ledger:
            service,_,_,_=setup_service(store,ledger,sender,clock=clock)
            clock.value += timedelta(days=1)
            # The worker imports the seam at invocation time.
            monkeypatch.setattr('mail_engine.stats.sender_session.active_claim_service',lambda _:service)
            getter=store.db.connection_manager.get_conn
            class FailCommit:
                def __init__(self, real): self.real=real
                def __getattr__(self,name):return getattr(self.real,name)
                def commit(self):
                    count=self.real.execute('SELECT count(*) FROM sender_day_work').fetchone()[0]
                    if count==2:
                        if committed:self.real.commit()
                        raise sqlite3.OperationalError('lost target commit acknowledgement')
                    self.real.commit()
            with monkeypatch.context() as patch:
                patch.setattr(store.db.connection_manager,'get_conn',lambda:FailCommit(getter()))
                run_thread(worker([sender]))
            assert ledger.failed.is_set() and controlled.created==0
    assert store.db.fetch_one('SELECT count(*) FROM sender_attempts')[0]==0
    assert store.db.fetch_one('SELECT count(*) FROM sender_day_work')[0]==1+int(committed)
    with BatchLedger(store.db) as resumed:
        service=SenderClaimService(resumed,clock=clock)
        draw=Mock(return_value=2)
        row=SenderDayAccounting(service,draw=draw).ensure_target(sender)
        assert row['target_messages']==2 and draw.call_count==int(not committed)


def test_worker_uses_persisted_target_and_ignores_pending_round_and_new_random_config(store,controlled):
    sender=seed(store,8)
    with BatchLedger(store.db) as ledger:
        setup_service(store,ledger,sender,clock=Clock(datetime.now(timezone.utc)),target=4)
        store.db.execute("UPDATE senders SET status='PENDING:999',rounds_completed=999 WHERE id=?",(sender,))
        run_thread(worker([sender]))
        assert controlled.composed==4  # fixture config is only 2 per session
        assert store.db.fetch_one('SELECT outcome FROM sender_attempts')[0]=='TARGET_REACHED'
        row=store.db.fetch_one('SELECT status,rounds_completed FROM senders WHERE id=?',(sender,))
        assert row['rounds_completed']==4 and '999' not in row['status']


@pytest.mark.parametrize('failures',[2,3])
def test_rejected_batches_do_not_satisfy_target_but_three_consecutive_failures_still_stop(store,controlled,monkeypatch,failures):
    sender=seed(store,8)
    original=sender_worker.MailSender._compose_and_send
    calls=[]
    def compose(sender,*args,**kwargs):
        calls.append(1)
        if len(calls)<=failures:
            sender._batch_ledger.prepare(sender._active_batch)
            return False
        return original(sender,*args,**kwargs)
    monkeypatch.setattr(sender_worker.MailSender,'_compose_and_send',compose)
    with BatchLedger(store.db) as ledger:
        setup_service(store,ledger,sender,clock=Clock(datetime.now(timezone.utc)),target=2)
        run_thread(worker([sender]))
        assert len(calls)==(4 if failures==2 else 3)
        assert store.db.fetch_one("SELECT count(*) FROM send_batches WHERE state='REJECTED'")[0]==failures
        assert store.db.fetch_one('SELECT outcome FROM sender_attempts')[0]==('TARGET_REACHED' if failures==2 else 'SESSION_FAILED')


def test_partial_confirmed_and_held_progress_survives_restart_with_exact_variable_membership(store,controlled,monkeypatch):
    sender=seed(store,90)
    monkeypatch.setattr(config,'EMAILS_PER_ACCOUNT_MIN',4)
    monkeypatch.setattr(config,'EMAILS_PER_ACCOUNT_MAX',4)
    with BatchLedger(store.db) as ledger:
        service,accounting,clock=day_after_activation(store,ledger,sender,target=4)
        session=session_for(service,sender)
        batch_result(session,20)
        batch_result(session,22)
        held=batch_result(session,21,'SEND_UNCONFIRMED')
        facts=accounting.session_facts(session.handle)
        assert (facts['remaining_messages'],facts['confirmed_recipients'],facts['held_recipients'])==(1,42,21)
        # End process/run without a sender completion; facts survive recovery.
    with BatchLedger(store.db) as ledger:
        service=SenderClaimService(ledger,clock=clock)
        monkeypatch.setattr('mail_engine.stats.sender_session.active_claim_service',lambda _:service)
        monkeypatch.setattr(config,'BCC_PER_EMAIL_MIN',22)
        monkeypatch.setattr(config,'BCC_PER_EMAIL_MAX',22)
        run_thread(worker([sender]))
        facts=SenderDayAccounting(service).facts(sender,'2026-09-23')
        assert controlled.composed==1
        assert (facts['confirmed_messages'],facts['confirmed_recipients'],facts['held_recipients'])==(3,64,21)
        assert facts['capacity_outcome']=='CAPACITY_HELD' and facts['remaining_messages']==0
        assert store.db.fetch_one('SELECT state FROM send_batches WHERE id=?',(held.id,))[0]=='UNCONFIRMED'
        assert store.db.fetch_one('SELECT count(*) FROM sender_attempts')[0]==2
        assert ';HELD:1;' in store.db.fetch_one('SELECT status FROM senders WHERE id=?',(sender,))[0]


def test_active_session_keeps_captured_business_date_across_midnight(store,monkeypatch):
    sender=seed(store,4)
    monkeypatch.setattr(config,'EMAILS_PER_ACCOUNT_MIN',2)
    monkeypatch.setattr(config,'EMAILS_PER_ACCOUNT_MAX',2)
    clock=Clock(datetime(2026,9,22,18,29,tzinfo=timezone.utc)) # Kolkata 23:59
    with BatchLedger(store.db) as ledger:
        service,_,_,_=setup_service(store,ledger,sender,clock=clock,target=2)
        session=session_for(service,sender)
        iterations=session.work_iterations()
        assert next(iterations)==1
        batch_result(session,1)
        clock.value += timedelta(minutes=2)
        assert next(iterations)==2
        batch_result(session,1)
        assert list(iterations)==[]
        session.loop_completed()
        session.finish()
        session.refresh_projection()
        assert store.db.fetch_one('SELECT status_date FROM senders WHERE id=?',(sender,))[0]=='2026-09-22'
        accounting=SenderDayAccounting(service)
        newday=accounting.ensure_target(sender)
        assert newday['business_date']=='2026-09-23'
        assert accounting.facts(sender,'2026-09-22')['confirmed_messages']==2
        assert accounting.facts(sender,'2026-09-23')['confirmed_messages']==0
        assert accounting.campaign_facts(sender)['remaining_attempts']==3


@pytest.mark.parametrize('state',['CONFIRMED','UNCONFIRMED','DISPATCH_ARMED','RESERVED','PREPARED','REJECTED'])
def test_daily_state_groups_are_exact_and_never_mix_held_into_confirmed(store,monkeypatch,state):
    sender=seed(store,5)
    monkeypatch.setattr(config,'EMAILS_PER_ACCOUNT_MIN',2)
    monkeypatch.setattr(config,'EMAILS_PER_ACCOUNT_MAX',2)
    with BatchLedger(store.db) as ledger:
        service,accounting,_=day_after_activation(store,ledger,sender)
        session=session_for(service,sender)
        batch=ledger.reserve(sender,3,sender_session=session)
        if state in ('PREPARED','DISPATCH_ARMED','CONFIRMED','UNCONFIRMED'):ledger.prepare(batch.id)
        if state in ('DISPATCH_ARMED','CONFIRMED','UNCONFIRMED'):ledger.arm(batch.id)
        if state in ('CONFIRMED','UNCONFIRMED','REJECTED'):
            ledger.record_result(batch.id,True if state=='CONFIRMED' else 'SEND_UNCONFIRMED' if state=='UNCONFIRMED' else False)
        f=accounting.session_facts(session.handle)
        assert f['confirmed_recipients']==(3 if state=='CONFIRMED' else 0)
        assert f['held_recipients']==(3 if state in ('UNCONFIRMED','DISPATCH_ARMED') else 0)
        assert f['reserved_recipients']==(3 if state in ('RESERVED','PREPARED') else 0)
        assert f['remaining_messages']==(2 if state=='REJECTED' else 1)


def test_unattributed_legacy_batches_stay_campaign_only_and_unknown_marker_is_preserved(store):
    sender=seed(store,9)
    with BatchLedger(store.db) as ledger:
        batch=ledger.reserve(sender,3)
        dispatch(ledger,batch)
        ledger.record_result(batch.id,True)
        store.db.execute("UPDATE senders SET status='792',status_date='2026-09-22' WHERE id=?",(sender,))
        service,_,_,_=setup_service(store,ledger,sender)
        accounting=SenderDayAccounting(service)
        day=accounting.facts(sender,'2026-09-22')
        assert day['confirmed_recipients']==0 and day['day_coverage']=='LEGACY_UNKNOWN'
        assert 'LEGACY_UNKNOWN' in compatibility_status(day) and ';RAW:792' in compatibility_status(day)
        campaign=accounting.campaign_facts(sender)
        assert campaign['confirmed_recipients']==3 and campaign['batches_without_attempt_attribution']==1
        assert campaign['historical_sender_attempts'] is None


def test_exact_completion_and_limit_projection_use_membership_not_max_bcc(store,monkeypatch):
    sender=seed(store,60)
    monkeypatch.setattr(config,'EMAILS_PER_ACCOUNT_MIN',2)
    monkeypatch.setattr(config,'EMAILS_PER_ACCOUNT_MAX',2)
    monkeypatch.setattr(config,'BCC_PER_EMAIL_MAX',99)
    with BatchLedger(store.db) as ledger:
        service,accounting,_=day_after_activation(store,ledger,sender)
        session=session_for(service,sender)
        batch_result(session,20)
        assert session.refresh_projection()=='PENDING:1'
        batch_result(session,22)
        assert session.refresh_projection()=='42'
        assert store.db.fetch_one('SELECT rounds_completed FROM senders WHERE id=?',(sender,))[0]==2
        assert accounting.campaign_facts(sender)['remaining_attempts']==3


def test_daily_limit_projection_and_next_day_gate_do_not_erase_held_work_or_refund_budget(store,monkeypatch):
    sender=seed(store,10)
    monkeypatch.setattr(config,'EMAILS_PER_ACCOUNT_MIN',3)
    monkeypatch.setattr(config,'EMAILS_PER_ACCOUNT_MAX',3)
    with BatchLedger(store.db) as ledger:
        service,accounting,clock=day_after_activation(store,ledger,sender,target=3)
        session=session_for(service,sender)
        batch_result(session,2)
        batch_result(session,3,'SEND_UNCONFIRMED')
        batch_result(session,1,'LIMIT_REACHED')
        session.stop('DAILY_LIMIT')
        session.finish()
        assert session.refresh_projection()=='L(2);HELD:1;RESERVED:0'
        clock.value += timedelta(hours=15)  # next business date but < 24h cooldown
        accounting.ensure_target(sender)
        assert service.claim_sender(sender,request_id='too-soon').disposition in ('COOLDOWN','DAILY_LIMIT')
        assert accounting.campaign_facts(sender)['remaining_attempts']==3


def test_export_rebuilds_after_lost_projection_and_uses_business_date_and_email_identity(store,monkeypatch):
    sender=seed(store,5)
    monkeypatch.setattr(config,'EMAILS_PER_ACCOUNT_MIN',2)
    monkeypatch.setattr(config,'EMAILS_PER_ACCOUNT_MAX',2)
    with BatchLedger(store.db) as ledger:
        service,accounting,clock=day_after_activation(store,ledger,sender)
        session=session_for(service,sender)
        batch_result(session,2)
        batch_result(session,3)
        # Stale counter plus reordered spreadsheet cannot change derived export.
        store.db.execute("UPDATE senders SET status='PENDING:999',rounds_completed=999 WHERE id=?",(sender,))
        write(store.sp,['Email','Password','Status'],[['other@example.test','pw','keep'],['s@example.test','pw','stale']])
        monkeypatch.setattr('mail_engine.stats.sender_day.SenderClaimService',lambda _:service)
        monkeypatch.setattr(store.sync,'_get_today_str',lambda:'01-01-2000')
        store.sync._export_senders()
        with store.sp.open(encoding='utf-8-sig',newline='') as file:rows=list(csv.reader(file))
        assert rows[0][-1]=='23-09-2026'
        assert rows[1][-1]=='keep' and rows[2][-1]=='5'
        assert accounting.session_facts(session.handle)['confirmed_recipients']==5


def test_projection_commit_failure_preserves_confirmed_ledger_and_stops_sending(store,monkeypatch):
    sender=seed(store,5)
    monkeypatch.setattr(config,'EMAILS_PER_ACCOUNT_MIN',2)
    monkeypatch.setattr(config,'EMAILS_PER_ACCOUNT_MAX',2)
    with pytest.raises(LedgerError):
        with BatchLedger(store.db) as ledger:
            service,_,_=day_after_activation(store,ledger,sender)
            session=session_for(service,sender)
            batch_result(session,3)
            store.db.execute("""CREATE TRIGGER fail_projection BEFORE UPDATE OF rounds_completed ON senders
                BEGIN SELECT RAISE(ABORT,'lost projection write'); END""")
            session.refresh_projection()
    assert ledger.failed.is_set()
    assert store.db.fetch_one("SELECT count(*) FROM send_batches WHERE state='CONFIRMED'")[0]==1
    assert store.db.fetch_one('SELECT state FROM sender_attempts')[0]=='ACTIVE'


def test_post_activation_new_sender_gets_target_without_becoming_legacy_or_resetting_budget(store,controlled,monkeypatch):
    sender=seed(store,8)
    with BatchLedger(store.db) as ledger:
        service,_,_,_=setup_service(store,ledger,sender,clock=Clock(datetime.now(timezone.utc)))
        new=store.db.execute("INSERT INTO senders(email,password,folder,campaign_id) VALUES ('new@example.test','pw','campaign-a',?)",
                             (ledger.campaign_id,))
        run_thread(worker([new]))
        accounting=SenderDayAccounting(service)
        facts=accounting.campaign_facts(new)
        assert facts['attempt_coverage']=='POST_ACTIVATION'
        assert facts['historical_sender_attempts']==0 and facts['remaining_attempts']==3
        assert store.db.fetch_one('SELECT target_messages FROM sender_day_work WHERE sender_id=?',(new,))[0]==2
        assert store.db.fetch_one('SELECT status FROM senders WHERE id=?',(new,))[0]=='2'
        assert store.db.fetch_one('SELECT count(*) FROM sender_legacy_baselines WHERE sender_id=?',(new,))[0]==0
        controlled.created=controlled.closed=0
        run_thread(worker([new]))
        assert controlled.created==0  # a fresh queue cannot reopen completed capacity


def test_stale_import_reorder_and_day_rollover_cannot_reset_target_held_work_or_consumed_attempt(store,monkeypatch):
    sender=seed(store,6)
    monkeypatch.setattr(config,'EMAILS_PER_ACCOUNT_MIN',3)
    monkeypatch.setattr(config,'EMAILS_PER_ACCOUNT_MAX',3)
    with BatchLedger(store.db) as ledger:
        service,accounting,clock=day_after_activation(store,ledger,sender,target=3)
        session=session_for(service,sender)
        batch_result(session,2)
        held=batch_result(session,2,'SEND_UNCONFIRMED')
        session.stop('CAPACITY_HELD')
        session.finish()
        before=accounting.facts(sender,'2026-09-23')
        write(store.sp,['Email','Password','01-01-2000'],[['new@example.test','pw',''],['s@example.test','pw','PENDING:999']])
        write(store.rp,['Email','01-01-2000'],[[f'r{i}@example.test',''] for i in reversed(range(6))])
        store.sync.import_from_excel()
        assert accounting.facts(sender,'2026-09-23')==before
        assert store.db.fetch_one('SELECT id FROM senders WHERE email=?',('s@example.test',))[0]==sender
        assert store.db.fetch_one('SELECT state FROM send_batches WHERE id=?',(held.id,))[0]=='UNCONFIRMED'
        clock.value += timedelta(days=1)
        assert accounting.ensure_target(sender)['target_messages']==3
        assert accounting.facts(sender,'2026-09-24')['confirmed_messages']==0
        assert accounting.facts(sender,'2026-09-23')==before
        assert accounting.campaign_facts(sender)['remaining_attempts']==3


@pytest.mark.parametrize('restriction',['BLOCKED','NEED_VERIFICATION'])
def test_projection_cannot_clear_durable_or_legacy_restriction(store,monkeypatch,restriction):
    sender=seed(store,3)
    monkeypatch.setattr(config,'EMAILS_PER_ACCOUNT_MIN',2)
    monkeypatch.setattr(config,'EMAILS_PER_ACCOUNT_MAX',2)
    with BatchLedger(store.db) as ledger:
        service,accounting,_=day_after_activation(store,ledger,sender)
        session=session_for(service,sender)
        store.db.execute('UPDATE senders SET status=?,restriction=NULL WHERE id=?',(restriction,sender))
        assert session.refresh_projection()==restriction
        assert store.db.fetch_one('SELECT status FROM senders WHERE id=?',(sender,))[0]==restriction
        assert accounting.campaign_facts(sender)['remaining_attempts']==3


def test_projection_read_failure_latches_persistence_stop(store,monkeypatch):
    sender=seed(store,3)
    with pytest.raises(LedgerError):
        with BatchLedger(store.db) as ledger:
            service,_,_,_=setup_service(store,ledger,sender)
            getter=store.db.connection_manager.get_conn
            class FailRead:
                def __init__(self,real):self.real=real
                def __getattr__(self,name):return getattr(self.real,name)
                def execute(self,sql,args=()):
                    if 'WITH batches AS' in sql:raise sqlite3.OperationalError('lost accounting read')
                    return self.real.execute(sql,args)
            monkeypatch.setattr(store.db.connection_manager,'get_conn',lambda:FailRead(getter()))
            SenderDayAccounting(service).facts(sender,'2026-09-22')
    assert ledger.failed.is_set()


def test_export_rejects_activated_campaign_without_owned_ledger(store):
    sender=seed(store,3)
    with BatchLedger(store.db) as ledger:
        setup_service(store,ledger,sender)
    before=store.sp.read_bytes()
    with pytest.raises(LedgerError,match='owned campaign ledger'):
        store.sync._export_senders()
    assert store.sp.read_bytes()==before


def test_timezone_snapshot_not_pc_date_controls_dst_work_day(store,monkeypatch):
    from tests.integration.test_sender_accounting import stage
    sender=seed(store,4)
    monkeypatch.setattr(config,'EMAILS_PER_ACCOUNT_MIN',2)
    monkeypatch.setattr(config,'EMAILS_PER_ACCOUNT_MAX',2)
    clock=Clock(datetime(2026,11,1,3,59,tzinfo=timezone.utc)) # New York Oct 31 23:59
    with BatchLedger(store.db) as ledger:
        _,policy=stage(ledger,business_timezone='America/New_York',retry_delay_seconds=0)
        service=SenderClaimService(ledger,clock=clock)
        service.activate_policy(policy['id'],operation_id='activate',reason='DST fixture',legacy_day_targets={sender:2})
        accounting=SenderDayAccounting(service,draw=Mock(return_value=2))
        assert accounting.ensure_target(sender)['business_date']=='2026-10-31'
        clock.value += timedelta(minutes=2)
        assert accounting.ensure_target(sender)['business_date']=='2026-11-01'
        clock.value=datetime(2026,11,1,5,30,tzinfo=timezone.utc)
        first=accounting.ensure_target(sender)
        clock.value += timedelta(hours=1) # repeat 01:30 after DST fallback
        assert accounting.ensure_target(sender)==first
        assert accounting.draw.call_count==1


def test_daily_targets_and_counts_are_scoped_to_campaign_not_duplicate_address(store,monkeypatch):
    from tests.integration.test_sender_accounting import stage
    sender=seed(store,4)
    monkeypatch.setattr(config,'EMAILS_PER_ACCOUNT_MIN',2)
    monkeypatch.setattr(config,'EMAILS_PER_ACCOUNT_MAX',2)
    with BatchLedger(store.db) as ledger:
        service,accounting,_=day_after_activation(store,ledger,sender)
        session=session_for(service,sender)
        batch_result(session,3)
        campaign_a=ledger.campaign_id
    monkeypatch.setattr(config,'ACTIVE_FOLDER','campaign-b')
    DatabaseManager.reset_instance()
    store.db=DatabaseManager()
    other=store.db.execute("INSERT INTO senders(email,folder,campaign_id) VALUES ('s@example.test','campaign-b',?)",(store.db.campaign_id,))
    with BatchLedger(store.db) as ledger:
        _,policy=stage(ledger,operation='policy-b')
        clock=Clock()
        service=SenderClaimService(ledger,clock=clock)
        service.activate_policy(policy['id'],operation_id='activate-b',reason='second campaign',legacy_day_targets={other:2})
        service.enroll_legacy_sender_budget(other,4,operation_id='enroll-b',reason='explicit second campaign allowance')
        clock.value+=timedelta(days=1)
        accounting=SenderDayAccounting(service)
        assert ledger.campaign_id!=campaign_a
        assert accounting.facts(other,'2026-09-23')['confirmed_recipients']==0
        assert accounting.ensure_target(other)['sender_id']==other
        assert accounting.campaign_facts(other)['remaining_attempts']==4
