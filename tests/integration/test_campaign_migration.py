"""Upgrade a frozen v1 schema, including failure after the v2 rebuild."""

import sqlite3

import pytest

from mail_engine.config import config
from mail_engine.stats import schema, schema_v2
from mail_engine.stats.sqlite_manager import SchemaManager
from mail_engine.stats.campaigns import bind_campaign, ensure_campaign, resolve_campaign


def version_one(path):
    with sqlite3.connect(path) as conn:
        for table in ('senders','recipients'):
            schema._create_entity(conn, table, table)  # frozen v1 definition
        conn.execute("""CREATE TABLE entity_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, entity_type TEXT NOT NULL,
            entity_id INTEGER NOT NULL, folder TEXT NOT NULL, action TEXT NOT NULL,
            previous_value TEXT,new_value TEXT,reason TEXT NOT NULL,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
        conn.execute("""INSERT INTO senders(id,email,password,folder,status,restriction,status_date,original_row)
            VALUES (23,'s@example.test','pw','old-name','L(88)','NEED_VERIFICATION','2000-01-01',7)""")
        conn.execute("""INSERT INTO recipients(id,email,folder,status,original_row,active,source_present)
            VALUES (41,'r@example.test','old-name','SEND_UNCONFIRMED',NULL,0,0)""")
        conn.execute("INSERT INTO recipients(id,email,folder) VALUES (99,'removed@example.test','old-name')")
        conn.execute('DELETE FROM recipients WHERE id=99')
        conn.execute("""INSERT INTO entity_events(id,entity_type,entity_id,folder,action,reason)
            VALUES (5,'senders',23,'old-name','restricted','operator review')""")
        conn.execute('PRAGMA user_version=1')


def test_v1_upgrade_preserves_entity_events_restrictions_and_sequence(tmp_path, monkeypatch):
    folder = tmp_path / 'new-name'
    folder.mkdir()
    path = folder / 'automation.db'
    version_one(path)
    monkeypatch.setattr(config, 'ACTIVE_FOLDER', 'new-name')
    SchemaManager.init_db(str(path))
    with sqlite3.connect(path) as conn:
        campaign = resolve_campaign(conn, str(path), 'new-name')
        sender = conn.execute('SELECT id,restriction,status,campaign_id,folder FROM senders').fetchone()
        assert sender == (23,'NEED_VERIFICATION','L(88)',campaign,'new-name')
        assert conn.execute('SELECT id,status,active,source_present,campaign_id FROM recipients').fetchone() == (
            41,'SEND_UNCONFIRMED',0,0,campaign)
        assert conn.execute('SELECT id,folder,reason,campaign_id FROM entity_events').fetchone() == (
            5,'old-name','operator review',campaign)
        new_id = conn.execute("INSERT INTO recipients(email,folder,campaign_id) VALUES ('new@example.test','new-name',?)",
                              (campaign,)).lastrowid
        assert new_id > 99
        assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
        with pytest.raises(sqlite3.IntegrityError, match='immutable'):
            conn.execute("UPDATE campaigns SET id='replacement'")
    backups = list(folder.glob(f'automation.pre_schema_v{schema.VERSION}_*.db'))
    assert len(backups) == 1
    with sqlite3.connect(backups[0]) as conn:
        assert conn.execute('PRAGMA user_version').fetchone() == (1,)
        assert conn.execute('SELECT status FROM recipients').fetchone() == ('SEND_UNCONFIRMED',)


def test_v2_failure_rolls_back_to_complete_v1_and_keeps_backup(tmp_path, monkeypatch):
    path = tmp_path / 'automation.db'
    version_one(path)
    upgrade = schema_v2.migrate_v2
    def interrupted(conn, folder):
        upgrade(conn, folder)
        raise RuntimeError('interrupted after ledger tables created')
    monkeypatch.setattr(schema_v2, 'migrate_v2', interrupted)
    with pytest.raises(RuntimeError, match='interrupted after ledger'):
        SchemaManager.init_db(str(path))
    with sqlite3.connect(path) as conn:
        assert conn.execute('PRAGMA user_version').fetchone() == (1,)
        assert conn.execute("SELECT name FROM sqlite_master WHERE name='send_batches'").fetchone() is None
        assert conn.execute('SELECT id,restriction FROM senders').fetchone() == (23,'NEED_VERIFICATION')
        assert conn.execute('SELECT id,reason FROM entity_events').fetchone() == (5,'operator review')
        assert conn.execute('PRAGMA integrity_check').fetchone() == ('ok',)
    assert len(list(tmp_path.glob(f'automation.pre_schema_v{schema.VERSION}_*.db'))) == 1


def test_ambiguous_multi_campaign_relocation_requires_explicit_binding(tmp_path, monkeypatch):
    folder = tmp_path / 'relocated'
    folder.mkdir()
    path = folder / 'automation.db'
    version_one(path)
    monkeypatch.setattr(config, 'ACTIVE_FOLDER', 'relocated')
    SchemaManager.init_db(str(path))
    with sqlite3.connect(path, isolation_level=None) as conn:
        original = conn.execute('SELECT campaign_id FROM senders').fetchone()[0]
        other = ensure_campaign(conn, 'other')
        with pytest.raises(ValueError, match='explicit campaign binding'):
            resolve_campaign(conn, str(path), 'relocated')
        assert conn.execute('SELECT folder_name FROM campaigns WHERE id=?', (original,)).fetchone() == ('old-name',)
        bind_campaign(conn, str(path), original)
        assert resolve_campaign(conn, str(path), 'relocated') == original
        assert conn.execute('SELECT folder_name FROM campaigns WHERE id=?', (other,)).fetchone() == ('other',)
