"""Keep CLI and storage connected to the same project/data locations."""

from pathlib import Path

from mail_engine import config as settings
from mail_engine.automation import sender_worker
from mail_engine.stats import sqlite_manager
from mail_engine.cli import get_base_path
from mail_engine.utils.path_helper import get_config_path, get_runtime_dir


def test_runtime_and_configuration_paths_share_the_project_root():
    root = Path(__file__).resolve().parents[2]
    assert Path(get_base_path()) == root
    assert Path(get_runtime_dir()) == root
    assert Path(settings.BASE_DIR) == root
    assert Path(get_config_path()) == root / "config" / "settings.json"
    assert Path(settings._SCHEDULES_PATH) == root / "config" / "schedules.yaml"
    assert settings.FOLDERS_CONFIG


def test_workers_and_storage_share_one_runtime_config_object():
    assert sender_worker.config is settings.config
    assert sqlite_manager.config is settings.config
