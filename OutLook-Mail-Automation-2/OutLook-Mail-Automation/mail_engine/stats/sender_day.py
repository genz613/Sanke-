"""Patch 3D daily targets and ledger-derived compatibility projections.

No queue admission, policy activation, batch mutation or native Send lives here.
"""

import random
from datetime import date
from zoneinfo import ZoneInfo

from mail_engine.config import config
from mail_engine.stats.batch_ledger import BatchLedger, LedgerError
from mail_engine.stats.sender_accounting import _positive_integer
from mail_engine.stats.sender_claims import SenderClaimService, utc


def day_facts(conn, campaign_id, sender_id, business_date):
    """Caller owns one transaction; unassociated history is never assigned a day."""
    day = conn.execute('''SELECT d.*,p.business_timezone FROM sender_day_work d
        JOIN campaign_sender_policy p ON p.id=d.policy_id
        WHERE d.campaign_id=? AND d.sender_id=? AND d.business_date=?''',
        (campaign_id, sender_id, business_date)).fetchone()
    result = dict(conn.execute('''WITH batches AS (
        SELECT b.*, (SELECT count(*) FROM send_batch_recipients r WHERE r.batch_id=b.id) AS members
        FROM send_batches b JOIN sender_attempt_batches m ON m.batch_id=b.id
        JOIN sender_attempts a ON a.id=m.attempt_id
        WHERE a.campaign_id=? AND a.sender_id=? AND a.business_date=?
    ) SELECT count(*) AS batch_reservations,
        coalesce(sum(state='CONFIRMED'),0) AS confirmed_messages,
        coalesce(sum(CASE WHEN state='CONFIRMED' THEN members ELSE 0 END),0) AS confirmed_recipients,
        coalesce(sum(state IN ('UNCONFIRMED','DISPATCH_ARMED')),0) AS held_messages,
        coalesce(sum(CASE WHEN state IN ('UNCONFIRMED','DISPATCH_ARMED') THEN members ELSE 0 END),0) AS held_recipients,
        coalesce(sum(state IN ('RESERVED','PREPARED')),0) AS reserved_messages,
        coalesce(sum(CASE WHEN state IN ('RESERVED','PREPARED') THEN members ELSE 0 END),0) AS reserved_recipients,
        coalesce(sum(state='REJECTED'),0) AS rejected_messages,
        coalesce(sum(state='REJECTED' AND reason='Outlook daily limit rejection'),0) AS limit_rejections
        FROM batches''', (campaign_id, sender_id, business_date)).fetchone())
    result.update(business_date=business_date, target_messages=day['target_messages'] if day else None,
                  policy_id=day['policy_id'] if day else None,
                  business_timezone=day['business_timezone'] if day else None)
    occupied = result['confirmed_messages'] + result['held_messages'] + result['reserved_messages']
    result['occupied_messages'] = occupied
    result['remaining_messages'] = max(0, day['target_messages'] - occupied) if day else None
    result['capacity_outcome'] = None
    if day and occupied >= day['target_messages']:
        result['capacity_outcome'] = ('CAPACITY_HELD' if result['held_messages'] or result['reserved_messages']
                                      else 'TARGET_REACHED')
    last = conn.execute('''SELECT outcome,state,next_retry_at FROM sender_attempts
        WHERE campaign_id=? AND sender_id=? AND business_date=? ORDER BY ordinal DESC LIMIT 1''',
        (campaign_id, sender_id, business_date)).fetchone()
    result['stop_reason'] = last['outcome'] if last else None
    result['attempt_state'] = last['state'] if last else None
    result['next_retry_at'] = last['next_retry_at'] if last else None
    baseline = conn.execute('SELECT * FROM sender_legacy_baselines WHERE campaign_id=? AND sender_id=?',
                            (campaign_id, sender_id)).fetchone()
    activation = conn.execute('''SELECT a.activated_at,p.business_timezone FROM campaign_sender_policy_activations a
        JOIN campaign_sender_policy p ON p.id=a.policy_id WHERE a.campaign_id=? AND a.activation_sequence=1''',
        (campaign_id,)).fetchone()
    activation_day = (utc(activation['activated_at']).astimezone(ZoneInfo(activation['business_timezone'])).date().isoformat()
                      if activation else None)
    result['historical_coverage'] = 'LEGACY_UNKNOWN' if baseline else 'POST_ACTIVATION'
    result['raw_legacy_status'] = baseline['raw_status'] if baseline else None
    result['day_coverage'] = ('UNKNOWN' if not activation_day or business_date < activation_day else
                              'LEGACY_UNKNOWN' if baseline and business_date == activation_day else 'COMPLETE')
    result['daily_limit'] = bool(result['limit_rejections'] or (day and day['gate_kind'] == 'DAILY_LIMIT'))
    return result


def compatibility_status(facts, restriction=None, hint=None):
    """Counts are scoped to business_date; legacy history never becomes exact zero."""
    if restriction:
        return restriction
    messages, recipients = facts['confirmed_messages'], facts['confirmed_recipients']
    if facts['daily_limit']:
        status = f'L({recipients})'
        if facts['held_messages'] or facts['reserved_messages']:
            status += f';HELD:{facts["held_messages"]};RESERVED:{facts["reserved_messages"]}'
    elif facts['capacity_outcome'] == 'TARGET_REACHED':
        status = str(recipients)
    elif facts['held_messages'] or facts['reserved_messages']:
        status = f'PENDING:{messages};HELD:{facts["held_messages"]};RESERVED:{facts["reserved_messages"]}'
    elif messages:
        status = f'PENDING:{messages}'
    elif hint == 'LOGGED_IN' and facts['attempt_state'] == 'ACTIVE':
        status = 'LOGGED_IN'
    elif facts['stop_reason'] in ('LOGIN_FAILED',):
        status = 'NOT_LOGINED'
    elif facts['stop_reason'] in ('BROWSER_START_FAILED','SESSION_FAILED','INTERRUPTED'):
        status = 'FAILED'
    else:
        status = 'PENDING'
    if facts['day_coverage'] != 'COMPLETE' and hint != 'LOGGED_IN':
        # Keep the exact attributed slice visible without implying an exact legacy total.
        status = f'PENDING:{messages};LEGACY_UNKNOWN;KNOWN:{status}'
        if facts['raw_legacy_status']:
            status += ';RAW:' + facts['raw_legacy_status']
    return status


class SenderDayAccounting:
    def __init__(self, service, *, draw=None):
        self.service = service
        self.ledger = service.ledger
        self.draw = draw or random.randint

    def ensure_target(self, sender_id):
        """Draw only on a missing date, inside the serialized insert transaction."""
        _positive_integer(sender_id, 'sender_id')
        with self.service._transaction() as conn:
            self.service.store._sender(conn, sender_id)
            policy = self.service._active_policy(conn)
            if policy is None:
                raise LedgerError('Daily targets require explicit policy activation')
            work_date = self.service._now().astimezone(ZoneInfo(policy['business_timezone'])).date().isoformat()
            old = conn.execute('SELECT * FROM sender_day_work WHERE campaign_id=? AND sender_id=? AND business_date=?',
                (self.ledger.campaign_id, sender_id, work_date)).fetchone()
            if old:
                if old['policy_id'] != policy['id'] or old['cycle_id'] != self.ledger.cycle_id:
                    raise LedgerError('Existing day belongs to a different policy/cycle')
                return dict(old)
            low, high = config.EMAILS_PER_ACCOUNT_MIN, config.EMAILS_PER_ACCOUNT_MAX
            _positive_integer(low, 'minimum message target')
            _positive_integer(high, 'maximum message target')
            if high < low:
                raise ValueError('Maximum message target must be at least minimum')
            target = self.draw(low, high)
            _positive_integer(target, 'drawn message target')
            if not low <= target <= high:
                raise ValueError('Drawn target is outside configured bounds')
            conn.execute('''INSERT INTO sender_day_work
                (campaign_id,sender_id,business_date,cycle_id,policy_id,target_messages) VALUES (?,?,?,?,?,?)''',
                (self.ledger.campaign_id,sender_id,work_date,self.ledger.cycle_id,policy['id'],target))
            return dict(conn.execute('SELECT * FROM sender_day_work WHERE campaign_id=? AND sender_id=? AND business_date=?',
                        (self.ledger.campaign_id,sender_id,work_date)).fetchone())

    def session_facts(self, handle):
        with self.service._transaction() as conn:
            attempt = self.service._owned(conn, handle)
            return day_facts(conn, attempt['campaign_id'], attempt['sender_id'], attempt['business_date'])

    def facts(self, sender_id, business_date):
        _positive_integer(sender_id, 'sender_id')
        if date.fromisoformat(business_date).isoformat() != business_date:
            raise ValueError('An ISO business date is required')
        with self.service._transaction() as conn:
            self.service.store._sender(conn, sender_id)
            return day_facts(conn, self.ledger.campaign_id, sender_id, business_date)

    def campaign_facts(self, sender_id):
        """Keep historical membership totals separate from attributed daily work."""
        with self.service._transaction() as conn:
            if self.service._active_policy(conn) is None:
                raise LedgerError('Daily accounting requires explicit policy activation')
            result = self.service.store.sender_facts(sender_id)
            legacy = conn.execute('SELECT 1 FROM sender_legacy_baselines WHERE campaign_id=? AND sender_id=?',
                                  (self.ledger.campaign_id, sender_id)).fetchone()
            result['attempt_coverage'] = 'LEGACY_UNKNOWN' if legacy else 'POST_ACTIVATION'
            result['historical_attempt_coverage'] = result['attempt_coverage']
            if not legacy:
                result['historical_sender_attempts'] = 0
            return result

    def project_session(self, handle, *, hint=None):
        with self.service._transaction() as conn:
            attempt = self.service._owned(conn, handle)
            sender = self.service.store._sender(conn, attempt['sender_id'])
            facts = day_facts(conn, attempt['campaign_id'], attempt['sender_id'], attempt['business_date'])
            restriction = sender['restriction'] or (sender['status'] if sender['status'] in ('BLOCKED','NEED_VERIFICATION') else None)
            status = compatibility_status(facts, restriction, hint)
            conn.execute('UPDATE senders SET status=?,status_date=?,rounds_completed=? WHERE id=? AND campaign_id=?',
                (status,attempt['business_date'],facts['confirmed_messages'],attempt['sender_id'],attempt['campaign_id']))
            return status


def sender_export_snapshot(db):
    """Project current business-day cells without relying on cached sender strings."""
    ledger = BatchLedger._active
    try:
        conn = db.connection_manager.get_conn()
        active = conn.execute('SELECT 1 FROM campaign_sender_policy_activations WHERE campaign_id=? LIMIT 1',
                              (db.campaign_id,)).fetchone()
        if not active:
            return None
        if ledger is None or ledger.db is not db or ledger.campaign_id != db.campaign_id:
            raise LedgerError('Activated export requires the owned campaign ledger')
        service = SenderClaimService(ledger)
        with service._transaction() as conn:
            policy = service._active_policy(conn)
            if policy is None:
                raise LedgerError('Activated export is missing its cycle policy')
            work_date = service._now().astimezone(ZoneInfo(policy['business_timezone'])).date().isoformat()
            rows = conn.execute('SELECT * FROM senders WHERE campaign_id=?', (ledger.campaign_id,)).fetchall()
            projected = []
            for sender in rows:
                facts = day_facts(conn, ledger.campaign_id, sender['id'], work_date)
                restriction = sender['restriction'] or (sender['status'] if sender['status'] in ('BLOCKED','NEED_VERIFICATION') else None)
                projected.append(dict(email=sender['email'],status=compatibility_status(facts,restriction),
                                      rounds_completed=facts['confirmed_messages']))
            return work_date, projected
    except BaseException as exc:
        if ledger is not None:
            ledger.failed.set()
        if isinstance(exc, Exception) and not isinstance(exc, LedgerError):
            raise LedgerError('Sender projection failed; sending stopped') from exc
        raise
