"""An invalid source list skips its folder after cleanup, never later folders."""

import csv
import sqlite3

import pytest

from mail_engine.cli import _process_discovered_folders
from mail_engine.config import config
from mail_engine.stats import DatabaseManager, SyncManager
from mail_engine.stats.batch_ledger import BatchLedger
from mail_engine.stats.stats_manager import DuplicateAddressesError
from mail_engine.templates import ContentManager


def _csv(path, headers, rows):
    with path.open("w", newline="", encoding="utf-8") as handle:
        csv.writer(handle).writerows([headers, *rows])


def test_duplicate_import_skips_only_its_folder_and_next_database_opens(tmp_path, monkeypatch, capsys):
    DatabaseManager.reset_instance()
    ContentManager.reset_instance()
    for name, recipients in (
        ("First", [["first@example.test", ""]]),
        ("Repeated", [["repeat@example.test", ""], ["REPEAT@example.test", ""]]),
        ("Last", [["last@example.test", ""]]),
    ):
        folder = tmp_path / name
        folder.mkdir()
        _csv(folder / "sender_list.csv", ["Email", "Password", "Status"], [])
        _csv(folder / "recipient_list.csv", ["Email", "Status"], recipients)

    visited = []

    def process_folder(name):
        visited.append(name)
        folder = tmp_path / name
        monkeypatch.setattr(config, "ACTIVE_FOLDER", name)
        monkeypatch.setattr(config, "DATA_DIR", str(folder))
        monkeypatch.setattr(config, "DB_PATH", str(folder / "automation.db"))
        monkeypatch.setattr(config, "SENDER_EXCEL_PATH", str(folder / "sender_list.csv"))
        monkeypatch.setattr(config, "RECIPIENT_EXCEL_PATH", str(folder / "recipient_list.csv"))
        DatabaseManager.reset_instance()
        ContentManager.reset_instance()
        db = DatabaseManager()
        try:
            with BatchLedger(db):
                SyncManager().import_from_excel()
        finally:
            db.close_all()
            ContentManager.reset_instance()

    try:
        skipped = _process_discovered_folders(["First", "Repeated", "Last"], process_folder)
        assert visited == ["First", "Repeated", "Last"]
        assert skipped == ["Repeated"]
        output = capsys.readouterr().out
        assert "Skipped Repeated" in output
        assert "recipients (recipient_list.csv)" in output
        assert "spreadsheet rows (first/repeated): 2/3" in output
        assert "preserving any sent or hold status" in output
        for name, expected_count, expected_run in (
            ("First", 1, "FINISHED"),
            ("Repeated", 0, "INTERRUPTED"),
            ("Last", 1, "FINISHED"),
        ):
            with sqlite3.connect(tmp_path / name / "automation.db") as conn:
                assert conn.execute("SELECT count(*) FROM recipients").fetchone()[0] == expected_count
                assert conn.execute("SELECT state FROM send_runs").fetchone()[0] == expected_run
    finally:
        DatabaseManager.reset_instance()
        ContentManager.reset_instance()


def test_only_duplicate_source_errors_are_skipped():
    def process_folder(name):
        if name == "Broken DB":
            raise RuntimeError("persistence unavailable")

    with pytest.raises(RuntimeError, match="persistence unavailable"):
        _process_discovered_folders(["Broken DB", "Later"], process_folder)


def test_duplicate_error_retains_every_first_and_repeated_row():
    pairs = [(4, 8), (4, 9), (12, 20), *((12, row) for row in range(31, 40))]
    error = DuplicateAddressesError("recipients", "Folder", pairs)
    assert error.row_pairs == tuple(pairs)
    assert "12 repeated rows across 2 addresses" in str(error)
    assert "4/8, 4/9, 12/20" in str(error)
    assert "(+2 more repeated rows)" in str(error)
    assert "12/39" not in str(error)


def test_headerless_duplicate_reports_current_file_rows(tmp_path, monkeypatch):
    DatabaseManager.reset_instance()
    ContentManager.reset_instance()
    _csv(tmp_path / "sender_list.csv", ["Email", "Password", "Status"], [])
    source = tmp_path / "recipient_list.csv"
    with source.open("w", newline="", encoding="utf-8") as handle:
        csv.writer(handle).writerows([
            ["repeat@example.test", ""],
            ["REPEAT@example.test", ""],
        ])
    original = source.read_bytes()
    for key, value in {
        "ACTIVE_FOLDER": "Headerless",
        "DATA_DIR": str(tmp_path),
        "DB_PATH": str(tmp_path / "automation.db"),
        "SENDER_EXCEL_PATH": str(tmp_path / "sender_list.csv"),
        "RECIPIENT_EXCEL_PATH": str(source),
    }.items():
        monkeypatch.setattr(config, key, value)
    try:
        with pytest.raises(DuplicateAddressesError) as caught:
            SyncManager().import_from_excel()
        assert caught.value.row_pairs == ((1, 2),)
        assert source.read_bytes() == original
    finally:
        DatabaseManager.reset_instance()
        ContentManager.reset_instance()
