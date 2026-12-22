"""Patch 3C bridge from a live worker capability to frozen batch operations."""

from uuid import uuid4

from mail_engine.sender import SenderManager
from mail_engine.stats.batch_ledger import BatchLedger, LedgerError
from mail_engine.stats.sender_claims import SenderClaimService


def active_claim_service(ledger):
    """Detect explicit activation before any browser creation; no implicit cutover."""
    if ledger is None:
        return None
    ledger.check_ready()
    with ledger._write() as conn:
        active = conn.execute('SELECT 1 FROM campaign_sender_policy_activations WHERE campaign_id=? LIMIT 1',
                              (ledger.campaign_id,)).fetchone()
    return SenderClaimService(ledger) if active else None


class SessionSenderManager(SenderManager):
    """Serialize compatibility status writes with the activated campaign ledger.

    The legacy helper starts a deferred SAVEPOINT. Acquire the write transaction
    before its first read so concurrent ledger commits cannot invalidate that
    read snapshot before UPDATE. Activated display counts come from the ledger.
    """

    def __init__(self, sender_excel_path, session):
        super().__init__(sender_excel_path)
        self.session = session

    def _update_status(self, row_idx, status):
        with self.session.service._transaction() as conn:
            attempt = self.session.service._owned(conn, self.session.handle)
            if attempt['sender_id'] != row_idx or attempt['state'] != 'ACTIVE':
                raise LedgerError('Compatibility status requires the owned ACTIVE sender')
            if status in ('BLOCKED', 'NEED_VERIFICATION'):
                super()._update_status(row_idx, status)
                return
        self.session.refresh_projection(hint=status)


class SenderSession:
    def __init__(self, service, handle):
        self.service, self.handle = service, handle
        self.ledger = service.ledger
        self.outcome = None
        self.failure_kind = None
        self.logged_in = False
        self.reservation_stop = None
        self.completed = False
        self.completion_id = str(uuid4())
        with service._transaction() as conn:
            row = service._owned(conn, handle)
            if row['state'] != 'ACTIVE':
                raise LedgerError('A sender session requires begin_attempt() to commit ACTIVE first')
            self.sender_id = row['sender_id']

    def login_succeeded(self):
        self.service.record_login(self.handle)
        self.logged_in = True

    def stop(self, outcome, failure_kind=None):
        self.outcome, self.failure_kind = outcome, failure_kind

    def interrupted(self, exc):
        self.stop('SESSION_FAILED' if self.logged_in else 'LOGIN_FAILED', type(exc).__name__)

    @staticmethod
    def _capacity(conn, row):
        day = conn.execute('''SELECT target_messages FROM sender_day_work
            WHERE campaign_id=? AND sender_id=? AND business_date=?''',
            (row['campaign_id'],row['sender_id'],row['business_date'])).fetchone()
        if day is None:
            raise LedgerError('The immutable sender work-date target is missing')
        counts = conn.execute('''SELECT count(*) AS occupied,
            coalesce(sum(b.state!='CONFIRMED'),0) AS held FROM sender_attempt_batches m
            JOIN sender_attempts a ON a.id=m.attempt_id JOIN send_batches b ON b.id=m.batch_id
            WHERE a.campaign_id=? AND a.sender_id=? AND a.business_date=? AND b.state!='REJECTED' ''',
            (row['campaign_id'],row['sender_id'],row['business_date'])).fetchone()
        if counts['occupied'] >= day['target_messages']:
            return 'CAPACITY_HELD' if counts['held'] else 'TARGET_REACHED'
        return None

    def validate_reservation(self, ledger, conn, sender_id):
        """Called inside reserve's transaction, before selecting recipient rows."""
        self.service.store._ready()
        if ledger is not self.ledger or BatchLedger.current() is not ledger:
            raise LedgerError('Reservation attempt belongs to a different ledger owner')
        row = self.service._owned(conn,self.handle)
        if row['sender_id'] != sender_id or row['state'] != 'ACTIVE' or row['login_at'] is None:
            raise LedgerError('Reservation requires this sender\'s ACTIVE, logged-in attempt')
        self.reservation_stop = self._capacity(conn,row)
        return self.reservation_stop is None

    def associate(self, conn, batch_id):
        self.service.store.associate_reserved_batch(conn,batch_id,self.handle.attempt_id)

    def no_recipients(self):
        self.reservation_stop = 'NO_RECIPIENTS'

    def loop_completed(self):
        with self.service._transaction() as conn:
            row = self.service._owned(conn,self.handle)
            reached = self._capacity(conn,row)
        self.stop(reached or 'SESSION_FAILED', None if reached else 'SESSION_LOOP_ENDED_BEFORE_DAILY_TARGET')

    def work_iterations(self):
        """Use the captured work date across midnight; REJECTED is not progress."""
        from mail_engine.stats.sender_day import SenderDayAccounting
        accounting = SenderDayAccounting(self.service)
        iteration = 1
        while True:
            facts = accounting.session_facts(self.handle)
            if facts['remaining_messages'] is None:
                self.ledger.failed.set()
                raise LedgerError('The immutable sender work-date target is missing')
            if facts['remaining_messages'] == 0:
                return
            yield iteration
            iteration += 1

    def refresh_projection(self, *, hint=None):
        from mail_engine.stats.sender_day import SenderDayAccounting
        return SenderDayAccounting(self.service).project_session(self.handle, hint=hint)

    def finish(self):
        """Resolve abandoned reservations using existing conservative batch rules.

        Never guess actual native invocation evidence. An armed orphan therefore
        remains UNCONFIRMED even if an exception occurred before native invocation.
        Persistence errors leave the sender open for next-run recovery.
        """
        if self.completed:
            return
        with self.service._transaction() as conn:
            row = self.service._owned(conn,self.handle)
            batches = conn.execute('''SELECT b.id FROM send_batches b JOIN sender_attempt_batches m ON m.batch_id=b.id
                WHERE m.attempt_id=? AND b.state IN ('RESERVED','PREPARED','DISPATCH_ARMED')''', (row['id'],)).fetchall()
        for batch in batches:
            self.ledger.record_result(batch['id'],False)
        self.service.complete_attempt(self.handle,self.outcome or 'SESSION_FAILED',
            operation_id=self.completion_id,reason='worker account session ended',failure_kind=self.failure_kind)
        self.completed = True
