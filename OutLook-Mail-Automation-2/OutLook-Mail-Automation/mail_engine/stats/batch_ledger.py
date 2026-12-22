"""Durable send boundary. No browser action is performed by this module.

The database lock belongs to one live process/run, not a time-based lease.
Only its owner can recover orphaned batches. Legacy PROCESSING rows have no
batch ownership and are deliberately excluded from recovery.
"""

from contextlib import contextmanager
from dataclasses import dataclass
import threading
from uuid import uuid4

from mail_engine.config import config
from mail_engine.stats.database_lock import DatabaseLock


# Correlates against the recipients table in reservation/legacy update queries.
# Durable batch history is an additional gate even if a compatibility status is cleared.
UNAVAILABLE_HISTORY = """NOT EXISTS (
    SELECT 1 FROM send_batch_recipients m JOIN send_batches b ON b.id=m.batch_id
    WHERE m.recipient_id=recipients.id AND m.campaign_id=recipients.campaign_id
    AND b.state IN ('CONFIRMED','UNCONFIRMED','DISPATCH_ARMED'))"""


class LedgerError(RuntimeError):
    """Persistence cannot prove a safe next action; stop sending for this run."""


@dataclass(frozen=True)
class ReservedBatch:
    id: str
    recipient_ids: tuple[int, ...]
    emails: tuple[str, ...]

    @property
    def payload(self):
        return "\n".join(self.emails)


class BatchLedger:
    _active = None

    def __init__(self, db):
        self.db = db
        self.path = config.DB_PATH
        self.run_id = str(uuid4())
        self.campaign_id = None
        self.cycle_id = None
        self.failed = threading.Event()
        self.running = False
        self.lock = DatabaseLock(self.path)

    @classmethod
    def current(cls):
        ledger = cls._active
        if ledger is None:
            raise LedgerError("Sending requires an active durable campaign run")
        ledger.check_ready()
        return ledger

    def check_ready(self):
        if not self.running or self.failed.is_set() or self.path != config.DB_PATH:
            raise LedgerError("Campaign persistence is unavailable; sending stopped")

    @contextmanager
    def _write(self):
        conn = None
        try:
            conn = self.db.connection_manager.get_conn()
            if conn.in_transaction:
                raise LedgerError("A send boundary cannot commit inside another transaction")
            conn.execute("BEGIN IMMEDIATE")
            if self.failed.is_set():
                raise LedgerError("Another worker stopped campaign persistence")
            yield conn
            conn.commit()
        except BaseException as exc:
            self.failed.set()
            if conn is not None:
                conn.rollback()
            if isinstance(exc, Exception) and not isinstance(exc, LedgerError):
                raise LedgerError("Batch persistence failed; sending stopped") from exc
            raise

    def __enter__(self):
        if BatchLedger._active is not None:
            raise LedgerError("A campaign run is already active in this process")
        self.lock.__enter__()
        try:
            self.campaign_id = self.db.campaign_id
            with self._write() as conn:
                cycle = conn.execute("SELECT id FROM campaign_cycles WHERE campaign_id=?",
                                     (self.campaign_id,)).fetchone()
                self.cycle_id = cycle[0] if cycle else str(uuid4())
                if not cycle:
                    conn.execute("INSERT INTO campaign_cycles(id,campaign_id) VALUES (?,?)",
                                 (self.cycle_id, self.campaign_id))
                self._recover(conn)
                conn.execute("""UPDATE send_runs SET state='INTERRUPTED',ended_at=CURRENT_TIMESTAMP
                    WHERE campaign_id=? AND state='ACTIVE'""", (self.campaign_id,))
                conn.execute("""INSERT INTO send_runs(id,campaign_id,cycle_id,state)
                    VALUES (?,?,?,'ACTIVE')""", (self.run_id, self.campaign_id, self.cycle_id))
            self.running = True
            BatchLedger._active = self
            return self
        except BaseException:
            self.lock.__exit__()
            raise

    def __exit__(self, exc_type, exc, tb):
        try:
            # CLI joins all workers before exiting this context. If a write
            # failed, retain the ACTIVE run for conservative startup recovery.
            if not self.failed.is_set():
                with self._write() as conn:
                    self._recover(conn, self.run_id)
                    conn.execute("UPDATE send_runs SET state=?,ended_at=CURRENT_TIMESTAMP WHERE id=?",
                                 ('INTERRUPTED' if exc_type else 'FINISHED', self.run_id))
            elif exc_type is None:
                raise LedgerError("Campaign stopped after a persistence failure; review held batches")
        finally:
            self.running = False
            BatchLedger._active = None
            self.lock.__exit__()

    @staticmethod
    def _event(conn, batch_id, previous, current, reason):
        conn.execute("""INSERT INTO send_batch_events(batch_id,previous_state,new_state,reason)
            VALUES (?,?,?,?)""", (batch_id, previous, current, reason))

    def _batch(self, conn, batch_id):
        batch = conn.execute("SELECT * FROM send_batches WHERE id=? AND campaign_id=? AND run_id=?",
                             (batch_id, self.campaign_id, self.run_id)).fetchone()
        if batch is None:
            raise LedgerError("Batch does not belong to the current campaign run")
        return batch

    def reserve(self, sender_id, size, *, sender_session=None):
        self.check_ready()
        if not isinstance(size, int) or size <= 0:
            raise ValueError("A positive batch size is required")
        with self._write() as conn:
            activated = conn.execute('SELECT 1 FROM campaign_sender_policy_activations WHERE campaign_id=? LIMIT 1',
                                     (self.campaign_id,)).fetchone()
            if activated:
                from mail_engine.stats.sender_session import SenderSession
                if not isinstance(sender_session, SenderSession):
                    raise LedgerError('Activated sender accounting requires a live sender session for reservation')
                if not sender_session.validate_reservation(self,conn,sender_id):
                    return None
            elif sender_session is not None:
                raise LedgerError('Sender session supplied without accounting activation')
            sender = conn.execute("""SELECT 1 FROM senders WHERE id=? AND campaign_id=?
                AND active=1 AND source_present=1 AND restriction IS NULL
                AND coalesce(status,'') NOT IN ('BLOCKED','NEED_VERIFICATION')""",
                (sender_id, self.campaign_id)).fetchone()
            if not sender:
                raise LedgerError("Sender is unavailable or belongs to another campaign")
            if config.DAILY_RECIPIENT_CAP is not None:
                # Count durable sends and held reservations across runs, using the same local day as the schedule.
                budget = conn.execute("""SELECT count(*) AS messages, coalesce(sum(recipient_count),0) AS occupied,
                    coalesce(sum(state IN ('RESERVED','PREPARED','DISPATCH_ARMED','UNCONFIRMED')),0) AS held
                    FROM send_batches WHERE campaign_id=? AND sender_id=? AND state!='REJECTED'
                    AND (state IN ('RESERVED','PREPARED') OR
                         date(coalesce(armed_at,created_at),'localtime')=date('now','localtime'))""",
                    (self.campaign_id, sender_id)).fetchone()
                remaining = config.DAILY_RECIPIENT_CAP - budget['occupied']
                if budget['messages'] >= config.EMAILS_PER_ACCOUNT_MAX or remaining < config.BCC_PER_EMAIL_MIN:
                    if sender_session is not None:
                        sender_session.reservation_stop = 'CAPACITY_HELD' if budget['held'] else 'TARGET_REACHED'
                    print("Daily sending schedule limit reached for this sender.")
                    return None
                size = min(size, remaining)
            rows = conn.execute(f"""SELECT id,email FROM recipients WHERE campaign_id=?
                AND active=1 AND source_present=1 AND reserved_batch_id IS NULL
                AND (status IS NULL OR status IN ('','None','NaN'))
                AND {UNAVAILABLE_HISTORY}
                ORDER BY original_row,id LIMIT ?""", (self.campaign_id, size)).fetchall()
            if not rows:
                if sender_session is not None:
                    sender_session.no_recipients()
                return None
            key = str(uuid4())
            conn.execute("""INSERT INTO send_batches
                (id,campaign_id,cycle_id,run_id,sender_id,state,recipient_count)
                VALUES (?,?,?,?,?,'RESERVED',?)""",
                (key, self.campaign_id, self.cycle_id, self.run_id, sender_id, len(rows)))
            conn.executemany("""INSERT INTO send_batch_recipients
                (batch_id,recipient_id,campaign_id,email_snapshot) VALUES (?,?,?,?)""",
                [(key, row['id'], self.campaign_id, row['email']) for row in rows])
            conn.executemany("UPDATE recipients SET status='PROCESSING',reserved_batch_id=? WHERE id=?",
                             [(key, row['id']) for row in rows])
            self._event(conn, key, None, 'RESERVED', 'recipients reserved')
            if sender_session is not None:
                sender_session.associate(conn,key)
            return ReservedBatch(key, tuple(row['id'] for row in rows), tuple(row['email'] for row in rows))

    def prepare(self, batch_id):
        self._advance(batch_id, 'RESERVED', 'PREPARED', 'prepared_at')

    def arm(self, batch_id):
        """Commit before invoking any Send control, including modal re-clicks."""
        self._advance(batch_id, 'PREPARED', 'DISPATCH_ARMED', 'armed_at')

    def _advance(self, batch_id, expected, state, timestamp):
        self.check_ready()
        with self._write() as conn:
            batch = self._batch(conn, batch_id)
            if batch['state'] == state:
                return
            if batch['state'] != expected:
                raise LedgerError(f"Cannot transition {batch['state']} to {state}")
            # A spreadsheet/import/operator edit must not release or remove a
            # recipient between reservation and the durable dispatch boundary.
            owned = conn.execute("""SELECT count(*) FROM recipients WHERE reserved_batch_id=?
                AND campaign_id=? AND active=1 AND source_present=1 AND status='PROCESSING'""",
                (batch_id, self.campaign_id)).fetchone()[0]
            if owned != batch['recipient_count']:
                raise LedgerError("Reserved recipient membership changed before dispatch")
            if not conn.execute("""SELECT 1 FROM senders WHERE id=? AND campaign_id=?
                AND active=1 AND source_present=1 AND restriction IS NULL
                AND coalesce(status,'') NOT IN ('BLOCKED','NEED_VERIFICATION')""",
                (batch['sender_id'], self.campaign_id)).fetchone():
                raise LedgerError("Sender eligibility changed before dispatch")
            conn.execute(f"UPDATE send_batches SET state=?,{timestamp}=CURRENT_TIMESTAMP WHERE id=?",
                         (state, batch_id))
            self._event(conn, batch_id, expected, state, 'validated compose' if state == 'PREPARED' else 'before Send invocation')

    def record_result(self, batch_id, result, *, send_not_invoked=False):
        """Persist a UI observation before the caller updates session counters.

        Arming governs crash recovery; it does not mean Send was invoked.
        The live owner may supply positive no-invocation evidence from the native
        click observer. A bare false result or an exception is not that evidence.
        """
        self.check_ready()
        with self._write() as conn:
            batch = self._batch(conn, batch_id)
            armed = batch['armed_at'] is not None
            if send_not_invoked and result is not False:
                raise LedgerError("No-invocation evidence contradicts the reported result")
            if result is True:
                if not armed:
                    raise LedgerError("Confirmation without a durable dispatch boundary")
                outcome, reason = 'CONFIRMED', 'Outlook send confirmation'
            elif result == 'LIMIT_REACHED':
                outcome, reason = 'REJECTED', 'Outlook daily limit rejection'
            elif send_not_invoked:
                outcome, reason = 'REJECTED', 'SEND_NOT_INVOKED'
            elif armed or result == 'SEND_UNCONFIRMED':
                outcome, reason = 'UNCONFIRMED', 'send outcome not proven'
            else:
                outcome, reason = 'REJECTED', 'aborted before dispatch'
            self._finish(conn, batch, outcome, reason)
            return 'SEND_UNCONFIRMED' if outcome == 'UNCONFIRMED' else result

    def _finish(self, conn, batch, outcome, reason):
        previous = batch['state']
        if previous == outcome:
            return
        if previous in ('CONFIRMED','REJECTED','UNCONFIRMED'):
            raise LedgerError("A terminal batch requires explicit reconciliation")
        owned = conn.execute("SELECT count(*) FROM recipients WHERE reserved_batch_id=? AND campaign_id=?",
                             (batch['id'], self.campaign_id)).fetchone()[0]
        if owned != batch['recipient_count']:
            raise LedgerError("Batch ownership is inconsistent; operator review required")
        status = {'CONFIRMED': 'USED', 'REJECTED': None, 'UNCONFIRMED': 'SEND_UNCONFIRMED'}[outcome]
        # Never clear a stricter imported hold. Retain ownership for uncertain
        # recipients so legacy status writers cannot release them.
        conn.execute("""UPDATE recipients SET
            status=CASE WHEN status='SEND_UNCONFIRMED' THEN status ELSE ? END,
            reserved_batch_id=CASE WHEN ?='UNCONFIRMED' THEN reserved_batch_id ELSE NULL END,
            updated_at=CURRENT_TIMESTAMP WHERE reserved_batch_id=? AND campaign_id=?""",
            (status, outcome, batch['id'], self.campaign_id))
        conn.execute("UPDATE send_batches SET state=?,reason=?,finished_at=CURRENT_TIMESTAMP WHERE id=?",
                     (outcome, reason, batch['id']))
        self._event(conn, batch['id'], previous, outcome, reason)

    def _recover(self, conn, run_id=None):
        sql = "SELECT * FROM send_batches WHERE campaign_id=? AND state IN ('RESERVED','PREPARED','DISPATCH_ARMED')"
        args = [self.campaign_id]
        if run_id:
            sql += ' AND run_id=?'
            args.append(run_id)
        for batch in conn.execute(sql, args).fetchall():
            armed = batch['state'] == 'DISPATCH_ARMED'
            self._finish(conn, batch, 'UNCONFIRMED' if armed else 'REJECTED',
                         'orphaned after dispatch armed' if armed else 'abandoned before dispatch')

    def totals(self, sender_id, *, run_id=None):
        """Exact confirmed batch membership, not BCC token or delivery proof."""
        sql = """SELECT
            coalesce(sum(state='CONFIRMED'),0) AS confirmed_messages,
            coalesce(sum(CASE WHEN state='CONFIRMED' THEN recipient_count ELSE 0 END),0) AS confirmed_recipients,
            coalesce(sum(CASE WHEN state IN ('UNCONFIRMED','DISPATCH_ARMED') THEN recipient_count ELSE 0 END),0) AS held_recipients,
            count(*) AS attempts FROM send_batches WHERE campaign_id=? AND sender_id=?"""
        args = [self.campaign_id, sender_id]
        if run_id:
            sql += ' AND run_id=?'
            args.append(run_id)
        return dict(self.db.fetch_one(sql, args))
