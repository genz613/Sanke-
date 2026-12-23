"""The four engine fixes the owner approved on 2026-12-23. Synthetic data only."""
import sys

import pytest
from mail_engine.config import config
from mail_engine.stats.stats_manager import SyncManager
from openpyxl import load_workbook

from mail_engine import cli


@pytest.mark.parametrize("rows, existing", [(2, True), (2, False), (5001, False)])
def test_text_starting_with_equals_survives_every_writer(tmp_path, rows, existing):
    files, path = SyncManager.__new__(SyncManager), str(tmp_path / "sender_list.xlsx")
    data = [[f"a{i}@example.test", "=1+1"] for i in range(rows)]
    for _ in range(2 if existing else 1):
        files._write_file(path, ["Email", "Password"], data)
    assert files._read_file(path) == (["Email", "Password"], data)
    assert load_workbook(path).active["B2"].data_type == "s"


@pytest.fixture
def no_browser(monkeypatch, tmp_path):
    """A run that reaches the campaign work fails the test before any file, database or browser is used."""
    def reached(*_a, **_k):
        raise AssertionError("the run started")
    monkeypatch.setattr("mail_engine.browser.browser_manager.BrowserManager._find_browser_path", lambda *_: "firefox")
    monkeypatch.setattr("mail_engine.stats.sqlite_manager.DatabaseManager.reset_instance", reached)
    monkeypatch.setitem(sys.modules, "win32com.client", None)      # no spoken "finished" message
    before = dict(vars(config))
    config.set_workspace_root(str(tmp_path))
    monkeypatch.setattr(config, "set_workspace_root", lambda *_: None, raising=False)
    yield tmp_path
    vars(config).clear()
    vars(config).update(before)


def test_run_without_a_schedule_is_refused(no_browser, capsys):
    with pytest.raises(ValueError, match="No sending schedule"):
        cli.run_cli(campaign="Devika")
    (no_browser / "Devika").mkdir()
    cli.run_cli()
    assert "Skipping" in capsys.readouterr().out
    assert not list(no_browser.rglob("*.db"))


def test_run_with_a_schedule_still_starts(no_browser):
    with pytest.raises(AssertionError, match="the run started"):
        cli.run_cli(campaign="Dev 2")
