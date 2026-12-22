"""Activated candidate scheduling. Only SenderClaimService authorizes execution.

No status-derived progress, queue-local retry counter, pass budget or browser
ownership lives here. Every scan reads durable facts under the owned ledger.
"""

import threading
from uuid import uuid4
from zoneinfo import ZoneInfo

from mail_engine.stats.batch_ledger import LedgerError, UNAVAILABLE_HISTORY
from mail_engine.stats.sender_claims import utc


class DurableSenderQueue:
    def __init__(self, service, *, scope=None):
        self.service = service
        self.ledger = service.ledger
        self.scope = frozenset(scope) if scope is not None else None
        self._changed = threading.Condition()
        self._in_flight = set()

    def _scan(self):
        """Advisory due IDs, future due time, candidate count; never consumes an attempt.

        Called while holding the queue condition. The claim transaction independently
        rechecks every predicate, including races for the last recipient.
        """
        with self.service._transaction() as conn:
            policy = self.service._active_policy(conn)
            if policy is None:
                raise LedgerError('Durable scheduling requires explicit policy activation')
            now = self.service._now()
            work_date = now.astimezone(ZoneInfo(policy['business_timezone'])).date().isoformat()
            if not conn.execute(f'''SELECT 1 FROM recipients WHERE campaign_id=? AND active=1 AND source_present=1
                AND reserved_batch_id IS NULL AND (status IS NULL OR status IN ('','None','NaN'))
                AND {UNAVAILABLE_HISTORY} LIMIT 1''', (self.ledger.campaign_id,)).fetchone():
                return [], None, 0
            senders = conn.execute('''SELECT s.id,s.original_row,b.enrollment_state,b.allowed_total,
                (SELECT count(*) FROM sender_attempts a WHERE a.campaign_id=s.campaign_id
                 AND a.sender_id=s.id AND a.cycle_id=?) AS attempts,
                EXISTS(SELECT 1 FROM sender_legacy_baselines l WHERE l.campaign_id=s.campaign_id AND l.sender_id=s.id) AS legacy,
                EXISTS(SELECT 1 FROM sender_attempts a WHERE a.campaign_id=s.campaign_id AND a.sender_id=s.id
                       AND a.state IN ('CLAIMED','ACTIVE')) AS has_owner,
                (SELECT next_retry_at FROM sender_attempts a WHERE a.campaign_id=s.campaign_id
                 AND a.sender_id=s.id AND a.cycle_id=? ORDER BY ordinal DESC LIMIT 1) AS retry_at
                FROM senders s LEFT JOIN sender_retry_budgets b
                    ON b.campaign_id=s.campaign_id AND b.sender_id=s.id AND b.cycle_id=?
                WHERE s.campaign_id=? AND s.active=1 AND s.source_present=1 AND s.restriction IS NULL
                    AND coalesce(s.status,'') NOT IN ('BLOCKED','NEED_VERIFICATION')
                ORDER BY attempts,s.original_row,s.id''',
                (self.ledger.cycle_id,self.ledger.cycle_id,self.ledger.cycle_id,self.ledger.campaign_id)).fetchall()
            ready, earliest, candidate_count = [], None, 0
            for sender in senders:
                key = sender['id']
                if key in self._in_flight or (self.scope is not None and key not in self.scope) or sender['has_owner']:
                    continue
                if sender['enrollment_state'] is None:
                    if sender['legacy']:
                        continue
                    # New identities will be enrolled by the unchanged claim transaction.
                elif sender['enrollment_state'] != 'ENROLLED' or sender['attempts'] >= sender['allowed_total']:
                    continue
                day = conn.execute('SELECT * FROM sender_day_work WHERE campaign_id=? AND sender_id=? AND business_date=?',
                    (self.ledger.campaign_id,key,work_date)).fetchone()
                if day:
                    if day['policy_id'] != policy['id'] or day['cycle_id'] != self.ledger.cycle_id:
                        raise LedgerError('Scheduled work date belongs to another policy/cycle')
                    occupied = conn.execute('''SELECT count(*) FROM sender_attempt_batches m
                        JOIN sender_attempts a ON a.id=m.attempt_id JOIN send_batches b ON b.id=m.batch_id
                        WHERE a.campaign_id=? AND a.sender_id=? AND a.business_date=? AND b.state!='REJECTED' ''',
                        (self.ledger.campaign_id,key,work_date)).fetchone()[0]
                    if occupied >= day['target_messages']:
                        continue
                gates = conn.execute('''SELECT gate_until_utc FROM sender_day_work
                    WHERE campaign_id=? AND sender_id=? AND gate_kind IS NOT NULL''',
                    (self.ledger.campaign_id,key)).fetchall()
                if any(gate[0] is None for gate in gates):
                    continue
                due = max([now] + ([utc(sender['retry_at'])] if sender['retry_at'] else []) +
                          [utc(gate[0]) for gate in gates])
                candidate_count += 1
                if due <= now:
                    ready.append(key)
                elif earliest is None or due < earliest:
                    earliest = due
            return ready, earliest, candidate_count

    def __len__(self):
        with self._changed:
            return self._scan()[2]

    def _take(self, ready):
        if not ready:
            return None
        row = ready[0]
        self._in_flight.add(row)
        return row

    def next_row(self):
        with self._changed:
            return self._take(self._scan()[0])

    def wait_for_row(self, stop_event=None):
        with self._changed:
            while not self.ledger.failed.is_set() and not (stop_event is not None and stop_event.is_set()):
                ready, earliest, _ = self._scan()
                row = self._take(ready)
                if row is not None:
                    return row
                if earliest is None and not self._in_flight:
                    return None
                # Timed waits observe the shared stop and durable UTC deadlines.
                # Completion wakes idle slots immediately; no browser waits here.
                while not self.ledger.failed.is_set() and not (stop_event is not None and stop_event.is_set()):
                    remaining = (earliest-self.service._now()).total_seconds() if earliest else None
                    if remaining is not None and remaining <= 0:
                        break
                    delay = min(0.25, remaining) if remaining is not None else 0.25
                    if self._changed.wait(delay):
                        break  # completion changed eligibility; otherwise avoid repeated DB scans
        return None

    def release(self, row):
        with self._changed:
            self._in_flight.discard(row)
            self._changed.notify_all()

    def in_flight(self):
        with self._changed:
            return set(self._in_flight)


def requeue_verified(service):
    """Explicit --retry-verified scope, using audited 3B transitions without grants."""
    with service._transaction() as conn:
        rows = conn.execute('''SELECT id FROM senders WHERE campaign_id=? AND active=1 AND source_present=1
            AND coalesce(restriction,status)='NEED_VERIFICATION' ORDER BY original_row,id''',
            (service.ledger.campaign_id,)).fetchall()
    for row in rows:
        service.operator_transition(row['id'],'verified_requeue',operation_id=str(uuid4()),
                                    reason='operator --retry-verified confirmed manual verification')
    return [row['id'] for row in rows]
