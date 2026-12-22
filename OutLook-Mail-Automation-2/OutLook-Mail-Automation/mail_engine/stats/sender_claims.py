"""Patch 3B services over frozen v3 storage; no worker or Send integration.

One committed account claim consumes one campaign-cycle attempt. Claims require
an explicit initial policy activation and a persisted day target (3D supplies
targets). No code in this module launches browsers or mutates batch outcomes.
"""

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
import json
import threading
from uuid import uuid4
from weakref import WeakKeyDictionary
from zoneinfo import ZoneInfo

from mail_engine.stats.batch_ledger import LedgerError, UNAVAILABLE_HISTORY
from mail_engine.stats.entities import daily_usage, event
from mail_engine.stats.schema_v3 import capture_legacy_baselines, ensure_unenrolled_budgets
from mail_engine.stats.sender_accounting import SenderAccountingStore, _positive_integer, _text


UTC = timezone.utc
OPEN = ('CLAIMED', 'ACTIVE')
OUTCOMES = frozenset(('TARGET_REACHED', 'CAPACITY_HELD', 'DAILY_LIMIT', 'NO_RECIPIENTS',
    'BROWSER_START_FAILED', 'LOGIN_FAILED', 'SESSION_FAILED', 'BLOCKED', 'NEED_VERIFICATION'))


def utc(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if value.tzinfo is None:  # existing SQLite CURRENT_TIMESTAMP is UTC
            value = value.replace(tzinfo=UTC)
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValueError('An aware UTC clock value is required')
    return value.astimezone(UTC)


def stamp(value):
    return utc(value).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def payload(**values):
    return json.dumps(values, sort_keys=True, separators=(',', ':'))


@dataclass(frozen=True, eq=False)
class AttemptHandle:
    """Live owner capability, never reconstructible from a database row."""
    attempt_id: str


@dataclass(frozen=True)
class ClaimResult:
    disposition: str
    attempt_id: str | None = None
    handle: AttemptHandle | None = None
    next_retry_at: str | None = None


class _RunState:
    def __init__(self):
        self.lock = threading.RLock()
        self.owners = {}
        self.recovered = False


class SenderClaimService:
    _registry = WeakKeyDictionary()
    _registry_lock = threading.Lock()

    def __init__(self, ledger, *, clock=None):
        self.store = SenderAccountingStore(ledger)
        self.ledger = ledger
        self.clock = clock or (lambda: datetime.now(UTC))
        with self._registry_lock:
            self.runtime = self._registry.setdefault(ledger, _RunState())
        self.recover()

    @contextmanager
    def _transaction(self, *, recovering=False):
        # Shared between service objects for this run. BEGIN IMMEDIATE and the
        # SQLite constraints remain the durable serialization/ownership boundary.
        try:
            with self.runtime.lock:
                self.store._ready()
                if not recovering and not self.runtime.recovered:
                    raise LedgerError('Sender recovery must commit before admission')
                with self.ledger._write() as conn:
                    yield conn
        except BaseException:
            self.ledger.failed.set()
            raise

    def _now(self):
        return utc(self.clock())

    def _active_policy(self, conn):
        row = conn.execute("""SELECT p.* FROM campaign_sender_policy p
            JOIN campaign_sender_policy_activations a ON a.policy_id=p.id
            WHERE a.campaign_id=? AND a.cycle_id=?
            ORDER BY a.activation_sequence DESC LIMIT 1""",
            (self.ledger.campaign_id, self.ledger.cycle_id)).fetchone()
        return row

    def _budget(self, conn, sender_id):
        return conn.execute('SELECT * FROM sender_retry_budgets WHERE campaign_id=? AND cycle_id=? AND sender_id=?',
            (self.ledger.campaign_id, self.ledger.cycle_id, sender_id)).fetchone()

    def _no_open(self, conn, sender_id=None):
        sql = "SELECT 1 FROM sender_attempts WHERE campaign_id=? AND state IN ('CLAIMED','ACTIVE')"
        args = [self.ledger.campaign_id]
        if sender_id is not None:
            sql += ' AND sender_id=?'
            args.append(sender_id)
        if conn.execute(sql, args).fetchone():
            raise LedgerError('Operator operation requires no live sender attempt')

    def activate_policy(self, policy_id, *, operation_id, reason, legacy_day_targets):
        """Initial cutover storage transaction only; never called by the CLI.

        Explicit targets for every existing identity avoid invented legacy daily
        capacity. This API intentionally does not implement later policy switches.
        """
        operation_id, reason = _text(operation_id, 'operation_id'), _text(reason, 'reason')
        targets = dict(legacy_day_targets)
        for sender_id, target in targets.items():
            _positive_integer(sender_id, 'sender_id')
            _positive_integer(target, 'target_messages')
        request = payload(reason=reason, targets=sorted(targets.items()))
        with self._transaction() as conn:
            policy = self.store._policy(conn, policy_id)
            old = conn.execute('SELECT * FROM campaign_sender_policy_activations WHERE operation_id=?', (operation_id,)).fetchone()
            if old:
                if (old['campaign_id'], old['cycle_id'], old['policy_id'], old['reason']) != (
                        self.ledger.campaign_id, self.ledger.cycle_id, policy_id, request):
                    raise LedgerError('Activation operation ID conflicts with prior request')
                return dict(old)
            self._no_open(conn)
            if self._active_policy(conn):
                raise LedgerError('Initial activation already exists; policy switches require later cutover support')
            senders = conn.execute('SELECT * FROM senders WHERE campaign_id=?', (self.ledger.campaign_id,)).fetchall()
            if set(targets) != {row['id'] for row in senders}:
                raise LedgerError('Activation needs explicit daily targets for every existing sender identity')
            now = self._now()
            zone = ZoneInfo(policy['business_timezone'])
            work_date = now.astimezone(zone).date().isoformat()
            capture_legacy_baselines(conn, self.ledger.campaign_id)
            ensure_unenrolled_budgets(conn, self.ledger.campaign_id)
            for sender in senders:
                day = conn.execute('SELECT * FROM sender_day_work WHERE campaign_id=? AND sender_id=? AND business_date=?',
                    (self.ledger.campaign_id, sender['id'], work_date)).fetchone()
                if day:
                    if (day['policy_id'], day['target_messages']) != (policy_id, targets[sender['id']]):
                        raise LedgerError('Activation conflicts with an existing immutable work-date snapshot')
                else:
                    conn.execute('''INSERT INTO sender_day_work
                        (campaign_id,sender_id,business_date,cycle_id,policy_id,target_messages)
                        VALUES (?,?,?,?,?,?)''', (self.ledger.campaign_id, sender['id'], work_date,
                        self.ledger.cycle_id, policy_id, targets[sender['id']]))
                # This is a one-time legacy admission conversion, not an exact
                # progress count. Unknown or future status dates require review.
                if daily_usage(sender['status']):
                    try:
                        old_day = date.fromisoformat(sender['status_date'])
                        if old_day > now.astimezone(zone).date():
                            raise ValueError('future legacy date')
                        boundary = datetime.combine(old_day + timedelta(days=1), time(), zone).astimezone(UTC)
                        if sender['status'].startswith(('L(', 'USED-L')):
                            boundary += timedelta(seconds=policy['daily_limit_cooldown_seconds'])
                        until = stamp(boundary)
                    except (ValueError, TypeError):
                        until = None
                    if until is None or utc(until) > now:
                        if day and day['gate_kind']:
                            if day['gate_until_utc'] is None:
                                continue  # preserve a stronger indefinite gate
                            if until is not None:
                                until = stamp(max(utc(until),utc(day['gate_until_utc'])))
                        conn.execute("""UPDATE sender_day_work SET gate_kind='LEGACY_REVIEW',
                            gate_reason='legacy usage at activation',gate_until_utc=?
                            WHERE campaign_id=? AND sender_id=? AND business_date=?""",
                            (until,self.ledger.campaign_id,sender['id'],work_date))
            conn.execute('''INSERT INTO campaign_sender_policy_activations
                (campaign_id,activation_sequence,cycle_id,policy_id,operation_id,activated_at,reason)
                VALUES (?,1,?,?,?,?,?)''', (self.ledger.campaign_id,self.ledger.cycle_id,policy_id,operation_id,stamp(now),request))
            return dict(conn.execute('SELECT * FROM campaign_sender_policy_activations WHERE operation_id=?', (operation_id,)).fetchone())

    def _change_budget(self, conn, sender_id, amount, operation_id, reason, kind, policy):
        prior = conn.execute('SELECT * FROM sender_budget_events WHERE operation_id=?', (operation_id,)).fetchone()
        if prior:
            delta = prior['new_allowance'] if kind == 'ENROLLED' else prior['new_allowance'] - prior['previous_allowance']
            if (prior['campaign_id'],prior['cycle_id'],prior['sender_id'],prior['event_kind'],prior['reason'],delta) != (
                    self.ledger.campaign_id,self.ledger.cycle_id,sender_id,kind,reason,amount):
                raise LedgerError('Budget operation ID conflicts with prior request')
            return dict(prior)
        self._no_open(conn, sender_id)
        budget = self._budget(conn, sender_id)
        if budget is None:
            conn.execute('INSERT INTO sender_retry_budgets(campaign_id,cycle_id,sender_id) VALUES (?,?,?)',
                (self.ledger.campaign_id,self.ledger.cycle_id,sender_id))
            budget = self._budget(conn, sender_id)
        previous = budget['allowed_total']
        if kind == 'ENROLLED':
            if budget['enrollment_state'] != 'REQUIRES_ENROLLMENT':
                raise LedgerError('Sender already enrolled; use an explicit additional grant')
            total = amount
            conn.execute("""UPDATE sender_retry_budgets SET enrollment_state='ENROLLED',policy_id=?,
                allowed_total=?,enrolled_at=? WHERE campaign_id=? AND cycle_id=? AND sender_id=?""",
                (policy['id'],total,stamp(self._now()),self.ledger.campaign_id,self.ledger.cycle_id,sender_id))
        else:
            if budget['enrollment_state'] != 'ENROLLED':
                raise LedgerError('Sender requires explicit enrollment before an additional grant')
            total = previous + amount
            conn.execute('UPDATE sender_retry_budgets SET allowed_total=? WHERE campaign_id=? AND cycle_id=? AND sender_id=?',
                (total,self.ledger.campaign_id,self.ledger.cycle_id,sender_id))
        conn.execute('''INSERT INTO sender_budget_events
            (operation_id,campaign_id,cycle_id,sender_id,event_kind,previous_allowance,new_allowance,reason)
            VALUES (?,?,?,?,?,?,?,?)''', (operation_id,self.ledger.campaign_id,self.ledger.cycle_id,sender_id,kind,previous,total,reason))
        return dict(conn.execute('SELECT * FROM sender_budget_events WHERE operation_id=?', (operation_id,)).fetchone())

    def enroll_legacy_sender_budget(self, sender_id, allowance, *, operation_id, reason):
        return self._operator_budget(sender_id, allowance, operation_id, reason, 'ENROLLED')

    def grant_sender_attempts(self, sender_id, additional, *, operation_id, reason):
        return self._operator_budget(sender_id, additional, operation_id, reason, 'ALLOWANCE_GRANTED')

    def _operator_budget(self, sender_id, amount, operation_id, reason, kind):
        _positive_integer(sender_id, 'sender_id')
        _positive_integer(amount, 'allowance', zero=kind == 'ENROLLED')
        operation_id, reason = _text(operation_id, 'operation_id'), _text(reason, 'reason')
        with self._transaction() as conn:
            self.store._sender(conn, sender_id)
            policy = self._active_policy(conn)
            if policy is None:
                raise LedgerError('Budget enrollment requires an explicitly activated policy')
            return self._change_budget(conn, sender_id, amount, operation_id, reason, kind, policy)

    def claim_sender(self, sender_id, *, request_id):
        _positive_integer(sender_id, 'sender_id')
        request_id = _text(request_id, 'request_id')
        handle = None
        with self._transaction() as conn:
            sender = self.store._sender(conn, sender_id)
            existing = conn.execute('SELECT * FROM sender_attempts WHERE claim_request_id=?', (request_id,)).fetchone()
            if existing:
                if (existing['campaign_id'],existing['cycle_id'],existing['sender_id']) != (
                        self.ledger.campaign_id,self.ledger.cycle_id,sender_id):
                    raise LedgerError('Claim request ID belongs to a different sender budget')
                owned = self.runtime.owners.get(existing['id'])
                if (owned and owned[1] is threading.current_thread()
                        and existing['run_id'] == self.ledger.run_id and existing['state'] == 'CLAIMED'):
                    return ClaimResult('OWNER_REPLAY', existing['id'], owned[0])
                return ClaimResult('ALREADY_RECORDED', existing['id'])
            policy = self._active_policy(conn)
            if policy is None:
                return ClaimResult('NOT_ACTIVATED')
            if not sender['active'] or not sender['source_present']:
                return ClaimResult('INACTIVE')
            if sender['restriction'] or sender['status'] in ('BLOCKED','NEED_VERIFICATION'):
                return ClaimResult(sender['restriction'] or sender['status'])
            budget = self._budget(conn, sender_id)
            if budget is None:
                legacy = conn.execute('SELECT 1 FROM sender_legacy_baselines WHERE campaign_id=? AND sender_id=?',
                    (self.ledger.campaign_id,sender_id)).fetchone()
                if legacy:
                    return ClaimResult('REQUIRES_ENROLLMENT')
                # Initial activation captured every pre-existing identity in its
                # transaction. No baseline/budget therefore means a new identity.
                self._change_budget(conn,sender_id,1+policy['retry_attempts'],
                    f'auto-enroll:{self.ledger.campaign_id}:{self.ledger.cycle_id}:{sender_id}',
                    'new identity after initial accounting activation','ENROLLED',policy)
                budget = self._budget(conn, sender_id)
            if budget['enrollment_state'] != 'ENROLLED':
                return ClaimResult('REQUIRES_ENROLLMENT')
            if conn.execute("SELECT 1 FROM sender_attempts WHERE campaign_id=? AND sender_id=? AND state IN ('CLAIMED','ACTIVE')",
                    (self.ledger.campaign_id,sender_id)).fetchone():
                return ClaimResult('IN_FLIGHT')
            count, ordinal = conn.execute('''SELECT count(*),coalesce(max(ordinal),0)+1 FROM sender_attempts
                WHERE campaign_id=? AND cycle_id=? AND sender_id=?''',
                (self.ledger.campaign_id,self.ledger.cycle_id,sender_id)).fetchone()
            if count >= budget['allowed_total']:
                return ClaimResult('BUDGET_EXHAUSTED')
            now = self._now()
            last = conn.execute('''SELECT next_retry_at FROM sender_attempts
                WHERE campaign_id=? AND cycle_id=? AND sender_id=? ORDER BY ordinal DESC LIMIT 1''',
                (self.ledger.campaign_id,self.ledger.cycle_id,sender_id)).fetchone()
            if last and last[0] and utc(last[0]) > now:
                return ClaimResult('COOLDOWN', next_retry_at=last[0])
            gates = conn.execute('SELECT gate_kind,gate_until_utc FROM sender_day_work WHERE campaign_id=? AND sender_id=? AND gate_kind IS NOT NULL',
                (self.ledger.campaign_id,sender_id)).fetchall()
            for gate in gates:
                if gate['gate_until_utc'] is None or utc(gate['gate_until_utc']) > now:
                    return ClaimResult(gate['gate_kind'], next_retry_at=gate['gate_until_utc'])
            work_date = now.astimezone(ZoneInfo(policy['business_timezone'])).date().isoformat()
            day = conn.execute('SELECT * FROM sender_day_work WHERE campaign_id=? AND sender_id=? AND business_date=?',
                (self.ledger.campaign_id,sender_id,work_date)).fetchone()
            if day is None:
                return ClaimResult('DAY_NOT_READY')
            if day['policy_id'] != policy['id'] or day['cycle_id'] != self.ledger.cycle_id:
                raise LedgerError('Work date does not belong to the activated policy/cycle')
            occupied = conn.execute('''SELECT count(*) FROM sender_attempt_batches m
                JOIN sender_attempts a ON a.id=m.attempt_id JOIN send_batches b ON b.id=m.batch_id
                WHERE a.campaign_id=? AND a.sender_id=? AND a.business_date=? AND b.state!='REJECTED' ''',
                (self.ledger.campaign_id,sender_id,work_date)).fetchone()[0]
            if occupied >= day['target_messages']:
                return ClaimResult('DAY_CAPACITY_OCCUPIED')
            if not conn.execute(f'''SELECT 1 FROM recipients WHERE campaign_id=? AND active=1 AND source_present=1
                AND reserved_batch_id IS NULL AND (status IS NULL OR status IN ('','None','NaN'))
                AND {UNAVAILABLE_HISTORY} LIMIT 1''', (self.ledger.campaign_id,)).fetchone():
                return ClaimResult('NO_RECIPIENTS')
            key = str(uuid4())
            conn.execute('''INSERT INTO sender_attempts
                (id,claim_request_id,campaign_id,cycle_id,sender_id,run_id,policy_id,business_date,ordinal,state,claimed_at)
                VALUES (?,?,?,?,?,?,?,?,?,'CLAIMED',?)''',
                (key,request_id,self.ledger.campaign_id,self.ledger.cycle_id,sender_id,
                 self.ledger.run_id,day['policy_id'],work_date,ordinal,stamp(now)))
            row = conn.execute('SELECT * FROM sender_attempts WHERE id=?', (key,)).fetchone()
            self._attempt_event(conn,row,f'claim:{request_id}','CLAIMED',None,'CLAIMED','account claim committed')
            handle = AttemptHandle(key)
        # Never publish an executable handle before the transaction commits.
        with self.runtime.lock:
            self.runtime.owners[key] = (handle,threading.current_thread())
        return ClaimResult('CLAIMED',key,handle)

    def _owned(self, conn, handle):
        if not isinstance(handle, AttemptHandle):
            raise LedgerError('A live sender claim capability is required')
        owner = self.runtime.owners.get(handle.attempt_id)
        if owner is None or owner[0] is not handle or owner[1] is not threading.current_thread():
            raise LedgerError('Attempt belongs to another live worker or a previous run')
        row = conn.execute('SELECT * FROM sender_attempts WHERE id=? AND campaign_id=? AND cycle_id=? AND run_id=?',
            (handle.attempt_id,self.ledger.campaign_id,self.ledger.cycle_id,self.ledger.run_id)).fetchone()
        if row is None:
            raise LedgerError('Attempt does not belong to this campaign run')
        return row

    @staticmethod
    def _attempt_event(conn, row, operation_id, kind, previous, current, reason):
        conn.execute('''INSERT INTO sender_attempt_events
            (operation_id,attempt_id,campaign_id,cycle_id,sender_id,run_id,event_kind,previous_state,new_state,reason)
            VALUES (?,?,?,?,?,?,?,?,?,?)''', (operation_id,row['id'],row['campaign_id'],row['cycle_id'],
            row['sender_id'],row['run_id'],kind,previous,current,reason))

    def begin_attempt(self, handle):
        """Consume the live launch permission once, BEFORE any browser creation."""
        with self._transaction() as conn:
            row = self._owned(conn, handle)
            if row['state'] != 'CLAIMED':
                return False
            conn.execute("UPDATE sender_attempts SET state='ACTIVE',started_at=? WHERE id=?", (stamp(self._now()),row['id']))
            self._attempt_event(conn,row,f'start:{row["id"]}','STARTED','CLAIMED','ACTIVE','before browser launch')
            return True

    def record_login(self, handle):
        with self._transaction() as conn:
            row = self._owned(conn, handle)
            if row['state'] != 'ACTIVE':
                raise LedgerError('Login observation requires an active attempt')
            if row['login_at'] is not None:
                return False
            conn.execute('UPDATE sender_attempts SET login_at=? WHERE id=?', (stamp(self._now()),row['id']))
            self._attempt_event(conn,row,f'login:{row["id"]}','LOGIN_SUCCEEDED','ACTIVE','ACTIVE','login observed by live owner')
            return True

    def _limit_until(self, observed, policy):
        zone = ZoneInfo(policy['business_timezone'])
        tomorrow = observed.astimezone(zone).date() + timedelta(days=1)
        boundary = datetime.combine(tomorrow,time(),zone).astimezone(UTC)
        return max(boundary, observed + timedelta(seconds=policy['daily_limit_cooldown_seconds']))

    def _limit_gate(self, conn, row, observed, policy):
        until = self._limit_until(observed,policy)
        day = conn.execute('SELECT * FROM sender_day_work WHERE campaign_id=? AND sender_id=? AND business_date=?',
            (row['campaign_id'],row['sender_id'],row['business_date'])).fetchone()
        if day['gate_kind'] and day['gate_until_utc'] is None:
            return until  # preserve a stronger indefinite operator gate
        if day['gate_until_utc']:
            until = max(until,utc(day['gate_until_utc']))
        conn.execute("""UPDATE sender_day_work SET gate_kind='DAILY_LIMIT',gate_reason='observed daily limit',gate_until_utc=?
            WHERE campaign_id=? AND sender_id=? AND business_date=?""",
            (stamp(until),row['campaign_id'],row['sender_id'],row['business_date']))
        return until

    def _finish(self, conn, row, outcome, failure_kind, now, operation_id, reason, *, interrupted=False):
        policy = self.store._policy(conn,row['policy_id'])
        retry_policy = conn.execute('''SELECT p.* FROM campaign_sender_policy p JOIN sender_retry_budgets b ON b.policy_id=p.id
            WHERE b.campaign_id=? AND b.cycle_id=? AND b.sender_id=?''',
            (row['campaign_id'],row['cycle_id'],row['sender_id'])).fetchone()
        due = now + timedelta(seconds=retry_policy['retry_delay_seconds'])
        limit_batches = conn.execute('''SELECT b.finished_at FROM send_batches b JOIN sender_attempt_batches m ON m.batch_id=b.id
            WHERE m.attempt_id=? AND b.state='REJECTED' AND b.reason='Outlook daily limit rejection' ''', (row['id'],)).fetchall()
        for batch in limit_batches:
            due = max(due,self._limit_gate(conn,row,utc(batch['finished_at']) if batch['finished_at'] else now,policy))
        if outcome == 'DAILY_LIMIT':
            due = max(due,self._limit_gate(conn,row,now,policy))
        if outcome in ('BLOCKED','NEED_VERIFICATION'):
            sender = self.store._sender(conn,row['sender_id'])
            restriction = 'BLOCKED' if sender['restriction'] == 'BLOCKED' else outcome
            conn.execute('UPDATE senders SET restriction=?,restriction_managed=1 WHERE id=?', (restriction,row['sender_id']))
            event(conn,'senders',row['sender_id'],'restricted',sender['restriction'],restriction,'sender attempt outcome')
        state = 'INTERRUPTED' if interrupted else 'FINISHED'
        conn.execute('''UPDATE sender_attempts SET state=?,outcome=?,failure_kind=?,ended_at=?,next_retry_at=? WHERE id=?''',
            (state,outcome,failure_kind,stamp(now),stamp(due),row['id']))
        self._attempt_event(conn,row,operation_id,'RECOVERED' if interrupted else 'FINISHED',row['state'],state,reason)

    def complete_attempt(self, handle, outcome, *, operation_id, reason, failure_kind=None):
        if outcome not in OUTCOMES:
            raise ValueError('A supported typed sender outcome is required')
        operation_id, reason = _text(operation_id,'operation_id'), _text(reason,'reason')
        if failure_kind is not None:
            failure_kind = _text(failure_kind,'failure_kind')
        request = payload(outcome=outcome,failure_kind=failure_kind,reason=reason)
        with self._transaction() as conn:
            row = self._owned(conn, handle)
            old = conn.execute('SELECT * FROM sender_attempt_events WHERE operation_id=?', (operation_id,)).fetchone()
            if old:
                if old['attempt_id'] != row['id'] or old['event_kind'] != 'FINISHED' or old['reason'] != request:
                    raise LedgerError('Completion operation ID conflicts with prior request')
                return dict(row)
            if row['state'] not in OPEN:
                raise LedgerError('Terminal attempt cannot be completed again with a new operation')
            if conn.execute("""SELECT 1 FROM sender_attempt_batches m JOIN send_batches b ON b.id=m.batch_id
                WHERE m.attempt_id=? AND b.state IN ('RESERVED','PREPARED','DISPATCH_ARMED')""", (row['id'],)).fetchone():
                raise LedgerError('Finalize outstanding batches before completing the sender attempt')
            self._finish(conn,row,outcome,failure_kind,self._now(),operation_id,request)
            return dict(conn.execute('SELECT * FROM sender_attempts WHERE id=?', (row['id'],)).fetchone())

    def recover(self):
        """Only previous-run attempts; the owning BatchLedger already recovered batches."""
        with self._transaction(recovering=True) as conn:
            rows = conn.execute("""SELECT * FROM sender_attempts WHERE campaign_id=? AND run_id!=?
                AND state IN ('CLAIMED','ACTIVE')""", (self.ledger.campaign_id,self.ledger.run_id)).fetchall()
            for row in rows:
                if conn.execute("""SELECT 1 FROM sender_attempt_batches m JOIN send_batches b ON b.id=m.batch_id
                    WHERE m.attempt_id=? AND b.state IN ('RESERVED','PREPARED','DISPATCH_ARMED')""", (row['id'],)).fetchone():
                    raise LedgerError('Frozen batch recovery must finish before sender recovery')
                self._finish(conn,row,'INTERRUPTED','PROCESS_INTERRUPTED',self._now(),
                    f'recover:{row["id"]}','previous run ended without an attempt disposition',interrupted=True)
        self.runtime.recovered = True
        return len(rows)

    def operator_transition(self, sender_id, action, *, operation_id, reason, business_date=None):
        """Audited unblock/requeue/reactivate/legacy-gate resolution; never grants."""
        if action not in ('unblock','verified_requeue','reactivate','resolve_legacy_gate'):
            raise ValueError('Unknown sender operator action')
        _positive_integer(sender_id,'sender_id')
        operation_id, reason = _text(operation_id,'operation_id'), _text(reason,'reason')
        if action == 'resolve_legacy_gate':
            if not isinstance(business_date,str) or date.fromisoformat(business_date).isoformat() != business_date:
                raise ValueError('An explicit ISO work date is required')
        elif business_date is not None:
            raise ValueError('Only gate resolution takes a work date')
        request = payload(action=action,sender_id=sender_id,campaign_id=self.ledger.campaign_id,
            cycle_id=self.ledger.cycle_id,business_date=business_date,reason=reason)
        audit_action = 'sender_operator:' + operation_id
        with self._transaction() as conn:
            sender = self.store._sender(conn,sender_id)
            prior = conn.execute('SELECT * FROM entity_events WHERE action=? AND entity_type=\'senders\'', (audit_action,)).fetchone()
            if prior:
                if prior['new_value'] != request:
                    raise LedgerError('Operator operation ID conflicts with prior request')
                return False
            self._no_open(conn,sender_id)
            if action == 'reactivate':
                if not sender['source_present']:
                    raise LedgerError('Reintroduce sender in source before reactivation')
                before = str(sender['active'])
                conn.execute('UPDATE senders SET active=1 WHERE id=?', (sender_id,))
            elif action == 'resolve_legacy_gate':
                day = conn.execute('SELECT * FROM sender_day_work WHERE campaign_id=? AND sender_id=? AND business_date=?',
                    (self.ledger.campaign_id,sender_id,business_date)).fetchone()
                if day is None or day['gate_kind'] != 'LEGACY_REVIEW':
                    raise LedgerError('An existing legacy review gate is required')
                before = payload(kind=day['gate_kind'],until=day['gate_until_utc'],reason=day['gate_reason'])
                conn.execute('''UPDATE sender_day_work SET gate_kind=NULL,gate_reason=NULL,gate_until_utc=NULL
                    WHERE campaign_id=? AND sender_id=? AND business_date=?''', (self.ledger.campaign_id,sender_id,business_date))
            else:
                expected = 'BLOCKED' if action == 'unblock' else 'NEED_VERIFICATION'
                effective = sender['restriction'] or sender['status']
                if effective != expected:
                    raise LedgerError('Sender restriction does not match the explicit operator action')
                before = expected
                conn.execute('''UPDATE senders SET restriction=NULL,restriction_managed=1,
                    status=CASE WHEN status IN ('BLOCKED','NEED_VERIFICATION') THEN 'PENDING' ELSE status END
                    WHERE id=?''', (sender_id,))
            event(conn,'senders',sender_id,audit_action,before,request,reason)
            return True
