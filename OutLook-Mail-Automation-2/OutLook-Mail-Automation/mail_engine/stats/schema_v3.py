"""Additive sender-accounting storage. Migration does not activate a scheduler.

All DDL runs inside schema.migrate's existing guarded transaction. Frozen v2
tables, batch states and safety triggers are never rebuilt or updated here.
"""

from mail_engine.stats.migration_safety import integrity_check


TABLES = (
    'campaign_sender_policy', 'campaign_sender_policy_activations',
    'sender_retry_budgets', 'sender_day_work',
    'sender_attempts', 'sender_attempt_events', 'sender_budget_events',
    'sender_attempt_batches', 'sender_legacy_baselines',
)


def capture_legacy_baselines(conn, campaign_id=None):
    """Snapshot pre-activation identities without guessing any historical count."""
    scope = '1=1' if campaign_id is None else 's.campaign_id=?'
    args = () if campaign_id is None else (campaign_id,)
    conn.execute("""INSERT INTO sender_legacy_baselines
        (campaign_id,sender_id,raw_status,raw_status_date,raw_rounds_completed,
         raw_restriction,was_active,was_source_present,coverage)
        SELECT s.campaign_id,s.id,s.status,s.status_date,s.rounds_completed,
               s.restriction,s.active,s.source_present,'HISTORICAL_ATTEMPTS_UNKNOWN'
        FROM senders s WHERE """ + scope + """ AND NOT EXISTS (
            SELECT 1 FROM sender_legacy_baselines b
            WHERE b.campaign_id=s.campaign_id AND b.sender_id=s.id)""", args)


def ensure_unenrolled_budgets(conn, campaign_id=None):
    """Existing cycles get zero allowance; never create cycles or a fresh grant."""
    scope = '' if campaign_id is None else ' AND s.campaign_id=?'
    args = () if campaign_id is None else (campaign_id,)
    conn.execute("""INSERT INTO sender_retry_budgets(campaign_id,cycle_id,sender_id)
        SELECT s.campaign_id,c.id,s.id FROM senders s
        JOIN campaign_cycles c ON c.campaign_id=s.campaign_id
        WHERE NOT EXISTS (SELECT 1 FROM sender_retry_budgets b
            WHERE b.campaign_id=s.campaign_id AND b.cycle_id=c.id AND b.sender_id=s.id)
        """ + scope, args)


def _immutable(conn, table, columns=None):
    conn.execute(f"""CREATE TRIGGER {table}_no_delete BEFORE DELETE ON {table}
        BEGIN SELECT RAISE(ABORT,'Accounting history cannot be deleted'); END""")
    fields = '' if columns is None else ' OF ' + ','.join(columns)
    condition = '' if columns is None else ' WHEN ' + ' OR '.join(
        f'NEW.{column} IS NOT OLD.{column}' for column in columns)
    conn.execute(f"""CREATE TRIGGER {table}_immutable BEFORE UPDATE{fields} ON {table}
        {condition} BEGIN SELECT RAISE(ABORT,'Accounting identity/snapshot is immutable'); END""")


def migrate_v3(conn):
    if not conn.in_transaction:
        raise RuntimeError('Schema v3 requires the guarded migration transaction')
    statements = [
        """CREATE TABLE campaign_sender_policy (
            id TEXT PRIMARY KEY NOT NULL, campaign_id TEXT NOT NULL, cycle_id TEXT NOT NULL,
            version INTEGER NOT NULL CHECK(typeof(version)='integer' AND version>0),
            operation_id TEXT NOT NULL UNIQUE CHECK(length(trim(operation_id))>0),
            business_timezone TEXT NOT NULL CHECK(length(trim(business_timezone))>0),
            retry_attempts INTEGER NOT NULL CHECK(typeof(retry_attempts)='integer' AND retry_attempts>=0),
            retry_delay_seconds INTEGER NOT NULL CHECK(typeof(retry_delay_seconds)='integer' AND retry_delay_seconds>=0),
            daily_limit_cooldown_seconds INTEGER NOT NULL
                CHECK(typeof(daily_limit_cooldown_seconds)='integer' AND daily_limit_cooldown_seconds>=0),
            reason TEXT NOT NULL CHECK(length(trim(reason))>0),
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(cycle_id,campaign_id) REFERENCES campaign_cycles(id,campaign_id),
            UNIQUE(campaign_id,cycle_id,version), UNIQUE(id,campaign_id,cycle_id))""",
        """CREATE TABLE campaign_sender_policy_activations (
            campaign_id TEXT NOT NULL, activation_sequence INTEGER NOT NULL
                CHECK(typeof(activation_sequence)='integer' AND activation_sequence>0),
            cycle_id TEXT NOT NULL, policy_id TEXT NOT NULL UNIQUE,
            operation_id TEXT NOT NULL UNIQUE CHECK(length(trim(operation_id))>0),
            activated_at TEXT NOT NULL
                CHECK(length(activated_at)=24 AND substr(activated_at,-1)='Z'
                    AND strftime('%Y-%m-%dT%H:%M:%fZ',activated_at) IS NOT NULL
                    AND strftime('%Y-%m-%dT%H:%M:%fZ',activated_at)=activated_at),
            reason TEXT NOT NULL CHECK(length(trim(reason))>0),
            PRIMARY KEY(campaign_id,activation_sequence),
            FOREIGN KEY(policy_id,campaign_id,cycle_id)
                REFERENCES campaign_sender_policy(id,campaign_id,cycle_id))""",
        """CREATE TABLE sender_retry_budgets (
            campaign_id TEXT NOT NULL, cycle_id TEXT NOT NULL, sender_id INTEGER NOT NULL,
            policy_id TEXT, enrollment_state TEXT NOT NULL DEFAULT 'REQUIRES_ENROLLMENT'
                CHECK(enrollment_state IN ('REQUIRES_ENROLLMENT','ENROLLED')),
            allowed_total INTEGER NOT NULL DEFAULT 0 CHECK(typeof(allowed_total)='integer' AND allowed_total>=0),
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, enrolled_at TEXT,
            CHECK((enrollment_state='REQUIRES_ENROLLMENT' AND allowed_total=0 AND enrolled_at IS NULL)
               OR (enrollment_state='ENROLLED' AND policy_id IS NOT NULL AND enrolled_at IS NOT NULL)),
            PRIMARY KEY(campaign_id,cycle_id,sender_id),
            FOREIGN KEY(sender_id,campaign_id) REFERENCES senders(id,campaign_id),
            FOREIGN KEY(cycle_id,campaign_id) REFERENCES campaign_cycles(id,campaign_id),
            FOREIGN KEY(policy_id,campaign_id,cycle_id) REFERENCES campaign_sender_policy(id,campaign_id,cycle_id))""",
        """CREATE TABLE sender_day_work (
            campaign_id TEXT NOT NULL, sender_id INTEGER NOT NULL, business_date TEXT NOT NULL
                CHECK(length(business_date)=10 AND date(business_date) IS NOT NULL
                      AND date(business_date)=business_date),
            cycle_id TEXT NOT NULL, policy_id TEXT NOT NULL,
            target_messages INTEGER NOT NULL CHECK(typeof(target_messages)='integer' AND target_messages>0),
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            gate_kind TEXT CHECK(gate_kind IN ('DAILY_LIMIT','LEGACY_REVIEW')),
            gate_reason TEXT, gate_until_utc TEXT,
            CHECK((gate_kind IS NULL AND gate_reason IS NULL AND gate_until_utc IS NULL)
                OR (gate_kind IS NOT NULL AND gate_reason IS NOT NULL AND length(trim(gate_reason))>0)),
            PRIMARY KEY(campaign_id,sender_id,business_date),
            UNIQUE(campaign_id,cycle_id,sender_id,business_date,policy_id),
            FOREIGN KEY(sender_id,campaign_id) REFERENCES senders(id,campaign_id),
            FOREIGN KEY(policy_id,campaign_id,cycle_id) REFERENCES campaign_sender_policy(id,campaign_id,cycle_id))""",
        """CREATE TABLE sender_attempts (
            id TEXT PRIMARY KEY NOT NULL, claim_request_id TEXT NOT NULL UNIQUE,
            campaign_id TEXT NOT NULL, cycle_id TEXT NOT NULL, sender_id INTEGER NOT NULL,
            run_id TEXT NOT NULL, policy_id TEXT NOT NULL, business_date TEXT NOT NULL,
            ordinal INTEGER NOT NULL CHECK(typeof(ordinal)='integer' AND ordinal>0),
            state TEXT NOT NULL CHECK(state IN ('CLAIMED','ACTIVE','FINISHED','INTERRUPTED')),
            outcome TEXT CHECK(outcome IN ('TARGET_REACHED','CAPACITY_HELD','DAILY_LIMIT','NO_RECIPIENTS',
                'BROWSER_START_FAILED','LOGIN_FAILED','SESSION_FAILED','BLOCKED','NEED_VERIFICATION','INTERRUPTED')),
            failure_kind TEXT, claimed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            started_at TEXT, login_at TEXT, ended_at TEXT, next_retry_at TEXT,
            CHECK(length(trim(claim_request_id))>0),
            CHECK((state IN ('CLAIMED','ACTIVE') AND outcome IS NULL AND ended_at IS NULL)
               OR (state='FINISHED' AND outcome IS NOT NULL AND outcome!='INTERRUPTED' AND ended_at IS NOT NULL)
               OR (state='INTERRUPTED' AND outcome='INTERRUPTED' AND ended_at IS NOT NULL)),
            UNIQUE(campaign_id,cycle_id,sender_id,ordinal), UNIQUE(id,campaign_id,cycle_id,sender_id,run_id),
            FOREIGN KEY(campaign_id,cycle_id,sender_id) REFERENCES sender_retry_budgets(campaign_id,cycle_id,sender_id),
            FOREIGN KEY(run_id,campaign_id,cycle_id) REFERENCES send_runs(id,campaign_id,cycle_id),
            FOREIGN KEY(campaign_id,cycle_id,sender_id,business_date,policy_id)
                REFERENCES sender_day_work(campaign_id,cycle_id,sender_id,business_date,policy_id))""",
        """CREATE UNIQUE INDEX idx_one_open_sender_attempt ON sender_attempts(campaign_id,sender_id)
            WHERE state IN ('CLAIMED','ACTIVE')""",
        "CREATE INDEX idx_sender_attempts_run ON sender_attempts(run_id,state)",
        """CREATE TABLE sender_attempt_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, operation_id TEXT NOT NULL UNIQUE
                CHECK(length(trim(operation_id))>0),
            attempt_id TEXT NOT NULL, campaign_id TEXT NOT NULL, cycle_id TEXT NOT NULL,
            sender_id INTEGER NOT NULL, run_id TEXT NOT NULL,
            event_kind TEXT NOT NULL CHECK(length(trim(event_kind))>0),
            previous_state TEXT, new_state TEXT, reason TEXT NOT NULL CHECK(length(trim(reason))>0),
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(attempt_id,campaign_id,cycle_id,sender_id,run_id)
                REFERENCES sender_attempts(id,campaign_id,cycle_id,sender_id,run_id))""",
        """CREATE TABLE sender_budget_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, operation_id TEXT NOT NULL UNIQUE
                CHECK(length(trim(operation_id))>0),
            campaign_id TEXT NOT NULL, cycle_id TEXT NOT NULL, sender_id INTEGER NOT NULL,
            event_kind TEXT NOT NULL CHECK(event_kind IN ('ENROLLED','ALLOWANCE_GRANTED')),
            previous_allowance INTEGER NOT NULL CHECK(typeof(previous_allowance)='integer' AND previous_allowance>=0),
            new_allowance INTEGER NOT NULL CHECK(typeof(new_allowance)='integer' AND new_allowance>=previous_allowance),
            reason TEXT NOT NULL CHECK(length(trim(reason))>0),
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(campaign_id,cycle_id,sender_id) REFERENCES sender_retry_budgets(campaign_id,cycle_id,sender_id))""",
        """CREATE TABLE sender_attempt_batches (
            batch_id TEXT PRIMARY KEY NOT NULL, attempt_id TEXT NOT NULL,
            campaign_id TEXT NOT NULL, cycle_id TEXT NOT NULL, sender_id INTEGER NOT NULL, run_id TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(batch_id,campaign_id) REFERENCES send_batches(id,campaign_id),
            FOREIGN KEY(attempt_id,campaign_id,cycle_id,sender_id,run_id)
                REFERENCES sender_attempts(id,campaign_id,cycle_id,sender_id,run_id))""",
        "CREATE INDEX idx_sender_attempt_batch_attempt ON sender_attempt_batches(attempt_id)",
        """CREATE TABLE sender_legacy_baselines (
            campaign_id TEXT NOT NULL, sender_id INTEGER NOT NULL,
            raw_status TEXT, raw_status_date TEXT, raw_rounds_completed INTEGER, raw_restriction TEXT,
            was_active INTEGER NOT NULL CHECK(was_active IN (0,1)),
            was_source_present INTEGER NOT NULL CHECK(was_source_present IN (0,1)),
            coverage TEXT NOT NULL CHECK(coverage='HISTORICAL_ATTEMPTS_UNKNOWN'),
            captured_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY(campaign_id,sender_id),
            FOREIGN KEY(sender_id,campaign_id) REFERENCES senders(id,campaign_id))""",
    ]
    for sql in statements:
        conn.execute(sql)
    for table in ('campaign_sender_policy', 'campaign_sender_policy_activations',
                  'sender_attempt_events', 'sender_budget_events', 'sender_attempt_batches', 'sender_legacy_baselines'):
        _immutable(conn, table)
    # A later activation selects a new immutable snapshot; sequence 1 is the
    # permanent campaign activation boundary. No retirement mutation is needed.
    conn.execute("""CREATE TRIGGER sender_policy_activation_order BEFORE INSERT ON campaign_sender_policy_activations
        WHEN NEW.activation_sequence != (SELECT coalesce(max(activation_sequence),0)+1
                FROM campaign_sender_policy_activations WHERE campaign_id=NEW.campaign_id)
          OR EXISTS (SELECT 1 FROM campaign_sender_policy_activations
                WHERE campaign_id=NEW.campaign_id AND activated_at>=NEW.activated_at)
          OR EXISTS (SELECT 1 FROM campaign_sender_policy_activations a
                JOIN campaign_sender_policy old ON old.id=a.policy_id
                JOIN campaign_sender_policy next ON next.id=NEW.policy_id
                WHERE a.campaign_id=NEW.campaign_id AND a.cycle_id=NEW.cycle_id
                    AND old.version>=next.version)
        BEGIN SELECT RAISE(ABORT,'Activation must append a later policy and boundary'); END""")
    # SQLite REPLACE can bypass delete triggers when recursive_triggers is off.
    # Reject conflicting inserts explicitly for the immutable policy contract.
    conn.execute("""CREATE TRIGGER sender_policy_no_replace BEFORE INSERT ON campaign_sender_policy
        WHEN EXISTS (SELECT 1 FROM campaign_sender_policy WHERE id=NEW.id
            OR operation_id=NEW.operation_id
            OR (campaign_id=NEW.campaign_id AND cycle_id=NEW.cycle_id AND version=NEW.version))
        BEGIN SELECT RAISE(ABORT,'Policy snapshot already exists'); END""")
    conn.execute("""CREATE TRIGGER sender_activation_no_replace BEFORE INSERT ON campaign_sender_policy_activations
        WHEN EXISTS (SELECT 1 FROM campaign_sender_policy_activations
            WHERE policy_id=NEW.policy_id OR operation_id=NEW.operation_id)
        BEGIN SELECT RAISE(ABORT,'Activation record already exists'); END""")
    # Guard every independent uniqueness conflict that could implicitly delete
    # durable accounting rows. These are INSERT guards: legitimate UPDATE-based
    # budget grants and attempt lifecycle transitions keep their existing rules.
    replacement_conflicts = {
        'sender_retry_budgets':
            'campaign_id=NEW.campaign_id AND cycle_id=NEW.cycle_id AND sender_id=NEW.sender_id',
        'sender_day_work':
            'campaign_id=NEW.campaign_id AND sender_id=NEW.sender_id AND business_date=NEW.business_date',
        'sender_attempts': """id=NEW.id OR claim_request_id=NEW.claim_request_id
            OR (campaign_id=NEW.campaign_id AND cycle_id=NEW.cycle_id
                AND sender_id=NEW.sender_id AND ordinal=NEW.ordinal)
            OR (campaign_id=NEW.campaign_id AND sender_id=NEW.sender_id
                AND state IN ('CLAIMED','ACTIVE') AND NEW.state IN ('CLAIMED','ACTIVE'))""",
        'sender_attempt_events': 'id=NEW.id OR operation_id=NEW.operation_id',
        'sender_budget_events': 'id=NEW.id OR operation_id=NEW.operation_id',
        'sender_legacy_baselines': 'campaign_id=NEW.campaign_id AND sender_id=NEW.sender_id',
    }
    for table, conflict in replacement_conflicts.items():
        conn.execute(f"""CREATE TRIGGER {table}_no_replace BEFORE INSERT ON {table}
            WHEN EXISTS (SELECT 1 FROM {table} WHERE {conflict})
            BEGIN SELECT RAISE(ABORT,'Accounting UNIQUE identity already exists; replacement is forbidden'); END""")
    _immutable(conn, 'sender_retry_budgets', ('campaign_id','cycle_id','sender_id','created_at'))
    _immutable(conn, 'sender_day_work', (
        'campaign_id','cycle_id','sender_id','business_date','policy_id','target_messages','created_at'))
    _immutable(conn, 'sender_attempts', (
        'id','claim_request_id','campaign_id','cycle_id','sender_id','run_id',
        'policy_id','business_date','ordinal','claimed_at'))
    conn.execute("""CREATE TRIGGER sender_budget_no_reset BEFORE UPDATE ON sender_retry_budgets
        WHEN NEW.allowed_total<OLD.allowed_total
          OR (OLD.enrollment_state='ENROLLED' AND NEW.enrollment_state!='ENROLLED')
          OR (OLD.policy_id IS NOT NULL AND NEW.policy_id IS NOT OLD.policy_id)
        BEGIN SELECT RAISE(ABORT,'An existing sender budget cannot be reset'); END""")
    conn.execute("""CREATE TRIGGER sender_attempt_terminal BEFORE UPDATE ON sender_attempts
        WHEN OLD.state IN ('FINISHED','INTERRUPTED') OR (OLD.state='ACTIVE' AND NEW.state='CLAIMED')
        BEGIN SELECT RAISE(ABORT,'Sender attempt history cannot be reopened or rewritten'); END""")
    conn.execute("""CREATE TRIGGER sender_attempt_enrollment BEFORE INSERT ON sender_attempts
        WHEN NOT EXISTS (SELECT 1 FROM sender_retry_budgets b WHERE b.campaign_id=NEW.campaign_id
            AND b.cycle_id=NEW.cycle_id AND b.sender_id=NEW.sender_id AND b.enrollment_state='ENROLLED')
        BEGIN SELECT RAISE(ABORT,'Sender budget requires explicit enrollment'); END""")
    conn.execute("""CREATE TRIGGER sender_attempt_observations BEFORE UPDATE ON sender_attempts
        WHEN (OLD.started_at IS NOT NULL AND NEW.started_at IS NOT OLD.started_at)
          OR (OLD.login_at IS NOT NULL AND NEW.login_at IS NOT OLD.login_at)
        BEGIN SELECT RAISE(ABORT,'Recorded sender observations cannot be erased or replaced'); END""")
    conn.execute("""CREATE TRIGGER sender_attempt_batch_owner BEFORE INSERT ON sender_attempt_batches
        WHEN EXISTS (SELECT 1 FROM sender_attempt_batches WHERE batch_id=NEW.batch_id)
          OR NOT EXISTS (SELECT 1 FROM send_batches b JOIN sender_attempts a ON a.id=NEW.attempt_id
            WHERE b.id=NEW.batch_id AND b.campaign_id=NEW.campaign_id AND b.cycle_id=NEW.cycle_id
              AND b.sender_id=NEW.sender_id AND b.run_id=NEW.run_id AND b.state='RESERVED'
              AND a.campaign_id=b.campaign_id AND a.cycle_id=b.cycle_id
              AND a.sender_id=b.sender_id AND a.run_id=b.run_id AND a.state IN ('CLAIMED','ACTIVE'))
        BEGIN SELECT RAISE(ABORT,'Batch and open attempt ownership must match at reservation'); END""")
    capture_legacy_baselines(conn)
    ensure_unenrolled_budgets(conn)
    integrity_check(conn)
