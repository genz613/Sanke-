"""Patch 3A persistence primitives; no claims, grants, scheduler or UI integration.

The caller supplies an owned BatchLedger context for its existing OS lock,
connection and fail-closed transactions. Policies are staged, never activated.
"""

from dataclasses import dataclass
from datetime import date
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from mail_engine.stats.batch_ledger import BatchLedger, LedgerError
from mail_engine.stats.schema_v3 import capture_legacy_baselines, ensure_unenrolled_budgets


def _positive_integer(value, name, *, zero=False):
    if type(value) is not int or value < (0 if zero else 1):
        raise ValueError(f'{name} must be a {"nonnegative" if zero else "positive"} integer')


def _text(value, name):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{name} must be nonblank text')
    return value.strip()


@dataclass(frozen=True)
class SenderPolicy:
    business_timezone: str
    retry_delay_seconds: int
    daily_limit_cooldown_seconds: int
    retry_attempts: int = 3

    def __post_init__(self):
        zone = _text(self.business_timezone, 'business_timezone')
        if zone != self.business_timezone:
            raise ValueError('business_timezone must be an exact IANA timezone name')
        try:
            ZoneInfo(zone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError('business_timezone must be a known IANA timezone; install tzdata if unavailable') from exc
        for field in ('retry_attempts', 'retry_delay_seconds', 'daily_limit_cooldown_seconds'):
            _positive_integer(getattr(self, field), field, zero=True)

    @property
    def initial_allowance(self):
        return 1 + self.retry_attempts


class SenderAccountingStore:
    def __init__(self, ledger):
        self.ledger = ledger
        self._ready()

    def _ready(self):
        self.ledger.check_ready()
        if BatchLedger.current() is not self.ledger:
            raise LedgerError('Sender accounting requires the current owned campaign run')

    def _sender(self, conn, sender_id):
        row = conn.execute('SELECT * FROM senders WHERE id=? AND campaign_id=?',
                           (sender_id, self.ledger.campaign_id)).fetchone()
        if row is None:
            raise LedgerError('Sender does not belong to the owned campaign')
        return row

    def _policy(self, conn, policy_id):
        row = conn.execute('SELECT * FROM campaign_sender_policy WHERE id=? AND campaign_id=? AND cycle_id=?',
                           (policy_id, self.ledger.campaign_id, self.ledger.cycle_id)).fetchone()
        if row is None:
            raise LedgerError('Policy does not belong to the owned campaign cycle')
        return row

    def stage_policy(self, policy, *, operation_id, reason):
        """Persist an immutable snapshot and zero-allowance legacy prerequisites."""
        if not isinstance(policy, SenderPolicy):
            raise ValueError('An explicitly configured SenderPolicy is required')
        operation_id, reason = _text(operation_id, 'operation_id'), _text(reason, 'reason')
        self._ready()
        values = (self.ledger.campaign_id, self.ledger.cycle_id, policy.business_timezone,
                  policy.retry_attempts, policy.retry_delay_seconds, policy.daily_limit_cooldown_seconds, reason)
        with self.ledger._write() as conn:
            old = conn.execute('SELECT * FROM campaign_sender_policy WHERE operation_id=?', (operation_id,)).fetchone()
            if old is not None:
                fields = ('campaign_id','cycle_id','business_timezone','retry_attempts',
                          'retry_delay_seconds','daily_limit_cooldown_seconds','reason')
                if tuple(old[field] for field in fields) != values:
                    raise LedgerError('Policy operation ID was reused with different settings or ownership')
                return dict(old)
            # Staging cannot race an account already executing under new accounting.
            if conn.execute("SELECT 1 FROM sender_attempts WHERE campaign_id=? AND state IN ('CLAIMED','ACTIVE')",
                            (self.ledger.campaign_id,)).fetchone():
                raise LedgerError('Cannot stage a policy while a sender attempt is open')
            version = conn.execute('SELECT coalesce(max(version),0)+1 FROM campaign_sender_policy WHERE campaign_id=? AND cycle_id=?',
                                   values[:2]).fetchone()[0]
            key = str(uuid4())
            conn.execute("""INSERT INTO campaign_sender_policy
                (id,version,operation_id,campaign_id,cycle_id,business_timezone,retry_attempts,
                 retry_delay_seconds,daily_limit_cooldown_seconds,reason)
                VALUES (?,?,?,?,?,?,?,?,?,?)""", (key, version, operation_id, *values))
            capture_legacy_baselines(conn, self.ledger.campaign_id)
            ensure_unenrolled_budgets(conn, self.ledger.campaign_id)
            return dict(self._policy(conn, key))

    def store_day_work(self, sender_id, business_date, policy_id, target_messages):
        """Save a supplied immutable target; no random draw, eligibility or rollover."""
        _positive_integer(sender_id, 'sender_id')
        _positive_integer(target_messages, 'target_messages')
        if not isinstance(business_date, str) or date.fromisoformat(business_date).isoformat() != business_date:
            raise ValueError('business_date must be YYYY-MM-DD')
        self._ready()
        with self.ledger._write() as conn:
            self._sender(conn, sender_id)
            self._policy(conn, policy_id)
            scope = (self.ledger.campaign_id, sender_id, business_date)
            old = conn.execute('SELECT * FROM sender_day_work WHERE campaign_id=? AND sender_id=? AND business_date=?',
                               scope).fetchone()
            if old is not None:
                if old['policy_id'] != policy_id or old['target_messages'] != target_messages:
                    raise LedgerError('A work-date target and policy snapshot cannot be replaced')
                return dict(old)
            conn.execute("""INSERT INTO sender_day_work
                (campaign_id,sender_id,business_date,cycle_id,policy_id,target_messages)
                VALUES (?,?,?,?,?,?)""", (*scope, self.ledger.cycle_id, policy_id, target_messages))
            return dict(conn.execute('SELECT * FROM sender_day_work WHERE campaign_id=? AND sender_id=? AND business_date=?',
                                     scope).fetchone())

    def associate_reserved_batch(self, conn, batch_id, attempt_id):
        """Caller must use the reservation transaction; never opens a second one.

        Not wired into BatchLedger.reserve in 3A. The DB trigger verifies full
        batch/attempt ownership and requires a RESERVED batch and an open attempt.
        """
        try:
            self._ready()
            if conn is not self.ledger.db.connection_manager.get_conn() or not conn.in_transaction:
                raise LedgerError('Association requires the owned reservation transaction')
            row = conn.execute("""SELECT * FROM sender_attempts
                WHERE id=? AND campaign_id=? AND cycle_id=? AND run_id=?""",
                (attempt_id, self.ledger.campaign_id, self.ledger.cycle_id, self.ledger.run_id)).fetchone()
            if row is None:
                raise LedgerError('Attempt does not belong to the current campaign run')
            old = conn.execute('SELECT attempt_id FROM sender_attempt_batches WHERE batch_id=?', (batch_id,)).fetchone()
            if old is not None:
                if old['attempt_id'] != attempt_id:
                    raise LedgerError('A batch cannot be reassigned to another attempt')
                return False
            conn.execute("""INSERT INTO sender_attempt_batches
                (batch_id,attempt_id,campaign_id,cycle_id,sender_id,run_id) VALUES (?,?,?,?,?,?)""",
                (batch_id, attempt_id, row['campaign_id'], row['cycle_id'], row['sender_id'], row['run_id']))
            return True
        except BaseException as exc:
            self.ledger.failed.set()
            if isinstance(exc, Exception) and not isinstance(exc, LedgerError):
                raise LedgerError('Batch/attempt association failed; sending stopped') from exc
            raise


    def sender_facts(self, sender_id):
        """Campaign-scoped persisted facts, explicitly excluding invented history."""
        _positive_integer(sender_id, 'sender_id')
        self._ready()
        try:
            conn = self.ledger.db.connection_manager.get_conn()
            self._sender(conn, sender_id)
            scope = (self.ledger.campaign_id, sender_id)
            # One SQL statement gives a consistent read snapshot across aggregates.
            row = conn.execute("""WITH batches AS (
                SELECT * FROM send_batches WHERE campaign_id=? AND sender_id=?
            ), attempts AS (
                SELECT * FROM sender_attempts WHERE campaign_id=? AND sender_id=?
            ), budget AS (
                SELECT * FROM sender_retry_budgets
                WHERE campaign_id=? AND sender_id=? AND cycle_id=?
            ) SELECT
                (SELECT enrollment_state FROM budget) AS budget_enrollment,
                (SELECT allowed_total FROM budget) AS allowed_total,
                (SELECT count(*) FROM attempts WHERE cycle_id=?) AS cycle_recorded_sender_attempts,
                (SELECT count(*) FROM attempts) AS recorded_sender_attempts,
                (SELECT count(*) FROM attempts WHERE login_at IS NOT NULL) AS recorded_successful_logins,
                count(*) AS batch_reservations,
                coalesce(sum(state='CONFIRMED'),0) AS confirmed_messages,
                coalesce(sum(CASE WHEN state='CONFIRMED' THEN recipient_count ELSE 0 END),0) AS confirmed_recipients,
                coalesce(sum(state IN ('UNCONFIRMED','DISPATCH_ARMED')),0) AS held_messages,
                coalesce(sum(CASE WHEN state IN ('UNCONFIRMED','DISPATCH_ARMED') THEN recipient_count ELSE 0 END),0) AS held_recipients,
                coalesce(sum(state IN ('RESERVED','PREPARED')),0) AS reserved_messages,
                coalesce(sum(NOT EXISTS(SELECT 1 FROM sender_attempt_batches m WHERE m.batch_id=batches.id)),0)
                    AS batches_without_attempt_attribution
                FROM batches""", (*scope, *scope, *scope, self.ledger.cycle_id, self.ledger.cycle_id)).fetchone()
            result = dict(row)
            result['budget_enrollment'] = result['budget_enrollment'] or 'NOT_INITIALIZED'
            result['enrolled'] = result['budget_enrollment'] == 'ENROLLED'
            result['remaining_attempts'] = (
                max(0, result['allowed_total'] - result['cycle_recorded_sender_attempts'])
                if result['enrolled'] else None)
            result['historical_sender_attempts'] = None
            result['historical_attempt_coverage'] = 'LEGACY_UNKNOWN'
            result['attempt_coverage'] = 'NOT_ACTIVATED_IN_PATCH_3A'
            return result
        except Exception as exc:
            self.ledger.failed.set()
            if isinstance(exc, LedgerError):
                raise
            raise LedgerError('Sender accounting read failed; sending stopped') from exc
