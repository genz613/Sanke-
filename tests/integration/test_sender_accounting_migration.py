"""Populated frozen-v2 migration tests; no live campaign files are opened."""

import sqlite3
from pathlib import Path

import pytest

from mail_engine.stats import schema, schema_v2, schema_v3, migration_safety
from mail_engine.stats.campaigns import ensure_campaign
from mail_engine.stats.database_lock import DatabaseLock
from mail_engine.stats.sqlite_manager import SchemaManager
from tests.integration.test_campaign_migration import version_one


def version_two(path):
    version_one(path)
    with sqlite3.connect(path) as conn:
        schema_v2.migrate_v2(conn, 'old-name')
        campaign = conn.execute('SELECT campaign_id FROM senders WHERE id=23').fetchone()[0]
        other = ensure_campaign(conn, 'other')
        conn.execute("INSERT INTO senders(email,password,folder,campaign_id,status,active,source_present) VALUES ('s@example.test','other-pw','other',?,'792',0,0)", (other,))
        conn.execute("INSERT INTO campaign_cycles(id,campaign_id) VALUES ('cycle',?)", (campaign,))
        conn.execute("INSERT INTO send_runs(id,campaign_id,cycle_id,state) VALUES ('run',?,'cycle','ACTIVE')", (campaign,))
        for n, state in enumerate(('RESERVED','PREPARED','DISPATCH_ARMED','CONFIRMED','REJECTED','UNCONFIRMED'), 1):
            batch_id = f'batch-{n}'
            status = {'CONFIRMED':'USED','REJECTED':None,'UNCONFIRMED':'SEND_UNCONFIRMED'}.get(state, 'PROCESSING')
            recipient = conn.execute("INSERT INTO recipients(email,folder,campaign_id,status,reserved_batch_id) VALUES (?,'old-name',?,?,?)",
                                     (f'batch{n}@example.test',campaign,status,
                                      None if state in ('CONFIRMED','REJECTED') else batch_id)).lastrowid
            conn.execute("""INSERT INTO send_batches(id,campaign_id,cycle_id,run_id,sender_id,state,recipient_count)
                VALUES (?,?,'cycle','run',23,?,1)""", (batch_id,campaign,state))
            conn.execute('INSERT INTO send_batch_recipients VALUES (?,?,?,?)',
                         (batch_id,recipient,campaign,f'batch{n}@example.test'))
            conn.execute("INSERT INTO send_batch_events(batch_id,new_state,reason) VALUES (?,?,'preserve event')", (batch_id,state))
        conn.execute('CREATE TABLE unrelated_history(note TEXT)')
        conn.execute("INSERT INTO unrelated_history VALUES ('retained')")
        conn.execute('PRAGMA user_version=2')
    return campaign, other


def snapshot_v2(conn):
    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
              if r[0] not in schema_v3.TABLES]
    return {
        table: (conn.execute('SELECT type,name,sql FROM sqlite_master WHERE tbl_name=? ORDER BY type,name', (table,)).fetchall(),
                conn.execute(f'SELECT * FROM "{table}" ORDER BY rowid').fetchall())
        for table in tables
    }


def test_v2_upgrade_adds_only_accounting_storage_and_unknown_baselines(tmp_path, monkeypatch):
    path = tmp_path / 'automation.db'
    campaign, other = version_two(path)
    with sqlite3.connect(path) as conn:
        before = snapshot_v2(conn)
        sequence = dict(conn.execute('SELECT name,seq FROM sqlite_sequence'))
    monkeypatch.setattr(schema_v2, 'migrate_v2', lambda *a: pytest.fail('v2 must not be rerun'))
    SchemaManager.init_db(str(path))
    with sqlite3.connect(path) as conn:
        assert conn.execute('PRAGMA user_version').fetchone() == (3,)
        assert snapshot_v2(conn) == before  # exact rows AND table/index/trigger definitions
        for table, seq in sequence.items():
            assert conn.execute('SELECT seq FROM sqlite_sequence WHERE name=?', (table,)).fetchone() == (seq,)
        assert conn.execute('SELECT raw_status,raw_restriction,raw_status_date,coverage FROM sender_legacy_baselines WHERE sender_id=23').fetchone() == (
            'L(88)','NEED_VERIFICATION','2000-01-01','HISTORICAL_ATTEMPTS_UNKNOWN')
        assert conn.execute('SELECT raw_status,was_active,was_source_present FROM sender_legacy_baselines WHERE campaign_id=?', (other,)).fetchone() == ('792',0,0)
        assert conn.execute('SELECT campaign_id,sender_id,enrollment_state,allowed_total,policy_id FROM sender_retry_budgets').fetchall() == [
            (campaign,23,'REQUIRES_ENROLLMENT',0,None)]
        # No fake cycle in the second campaign, no fake attempts/logins or policy values.
        for table in ('campaign_sender_policy','sender_attempts','sender_attempt_events','sender_budget_events','sender_day_work','sender_attempt_batches'):
            assert conn.execute(f'SELECT count(*) FROM {table}').fetchone() == (0,)
        assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
    backups = list(tmp_path.glob('automation.pre_schema_v3_*.db'))
    assert len(backups) == 1
    with sqlite3.connect(backups[0]) as conn:
        assert conn.execute('PRAGMA user_version').fetchone() == (2,)
        assert snapshot_v2(conn) == before
    SchemaManager.init_db(str(path))
    assert list(tmp_path.glob('automation.pre_schema_v3_*.db')) == backups


@pytest.mark.parametrize('error', [RuntimeError, KeyboardInterrupt])
def test_interrupted_v3_import_rolls_back_all_accounting_tables_and_keeps_v2(tmp_path, monkeypatch, error):
    path = tmp_path / 'automation.db'
    version_two(path)
    with sqlite3.connect(path) as conn:
        before = snapshot_v2(conn)
    migrate = schema_v3.migrate_v3
    def fail(conn):
        migrate(conn)
        raise error('interrupted v3 migration')
    monkeypatch.setattr(schema_v3, 'migrate_v3', fail)
    with pytest.raises(error, match='interrupted v3'):
        SchemaManager.init_db(str(path))
    with sqlite3.connect(path) as conn:
        assert conn.execute('PRAGMA user_version').fetchone() == (2,)
        assert snapshot_v2(conn) == before
        for table in schema_v3.TABLES:
            assert conn.execute('SELECT name FROM sqlite_master WHERE name=?', (table,)).fetchone() is None
    assert len(list(tmp_path.glob('automation.pre_schema_v3_*.db'))) == 1
    assert not Path(str(path)+'.migration_pending.json').exists()
    monkeypatch.setattr(schema_v3, 'migrate_v3', migrate)
    SchemaManager.init_db(str(path))


def test_v3_backup_includes_committed_wal_and_postcommit_failure_requires_review(tmp_path, monkeypatch):
    path = tmp_path / 'automation.db'
    version_two(path)
    writer = sqlite3.connect(path)
    writer.execute('PRAGMA journal_mode=WAL')
    writer.execute("INSERT INTO unrelated_history VALUES ('committed WAL row')")
    writer.commit()
    original = migration_safety.integrity_check
    def fail_after_commit(conn):
        original(conn)
        if not conn.in_transaction and conn.execute('PRAGMA user_version').fetchone()[0] == 3:
            raise RuntimeError('v3 postcommit validation failed')
    monkeypatch.setattr(migration_safety, 'integrity_check', fail_after_commit)
    try:
        with pytest.raises(RuntimeError, match='postcommit'):
            SchemaManager.init_db(str(path))
        backup, = tmp_path.glob('automation.pre_schema_v3_*.db')
        with sqlite3.connect(backup) as conn:
            assert conn.execute('PRAGMA user_version').fetchone() == (2,)
            assert conn.execute('SELECT * FROM unrelated_history').fetchall() == [('retained',),('committed WAL row',)]
        assert Path(str(path)+'.migration_pending.json').exists()
        monkeypatch.setattr(migration_safety, 'integrity_check', original)
        with pytest.raises(RuntimeError, match='operator review'):
            SchemaManager.init_db(str(path))
    finally:
        writer.close()


def test_v3_migration_requires_exclusive_lock_and_old_binary_rejects_v3(tmp_path, monkeypatch):
    path = tmp_path / 'automation.db'
    version_two(path)
    with DatabaseLock(path):
        with pytest.raises(RuntimeError, match='already in use'):
            SchemaManager.init_db(str(path))
    with sqlite3.connect(path) as conn:
        assert conn.execute('PRAGMA user_version').fetchone() == (2,)
    SchemaManager.init_db(str(path))
    monkeypatch.setattr(schema, 'VERSION', 2)  # the existing old-binary version guard
    with pytest.raises(ValueError, match='newer than supported'):
        SchemaManager.init_db(str(path))
