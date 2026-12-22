"""One runtime settings file, with no example-file or stale-default override."""

import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from mail_engine import config as settings
from mail_engine.automation import proxy_handler


@pytest.fixture
def settings_path(tmp_path, monkeypatch):
    path = tmp_path / 'config' / 'settings.json'
    monkeypatch.setattr(settings.ConfigManager, '_instance', None)
    monkeypatch.setattr(settings, 'get_config_path', lambda: str(path))
    monkeypatch.setattr(settings, 'config', settings.AppConfig())
    monkeypatch.setattr(proxy_handler, 'configure', Mock())
    return path


def test_first_start_creates_one_settings_file_with_eight_slots(settings_path):
    manager = settings.ConfigManager()
    manager.sync_to_app_config()
    assert json.loads(settings_path.read_text())['parallel_instances'] == 8
    assert settings.config.PARALLEL_INSTANCES == 8
    assert list(settings_path.parent.glob('*.json')) == [settings_path]


def test_existing_settings_are_authoritative_and_not_rewritten(settings_path):
    settings_path.parent.mkdir()
    original = '{"parallel_instances": 8, "stagger_delay_min": 0, "stagger_delay_max": 0}'
    settings_path.write_text(original, encoding='utf-8-sig')
    before = settings_path.read_bytes()
    # A leftover example from an old installation cannot override the live file.
    (settings_path.parent / 'settings.example.json').write_text('{"parallel_instances": 2}')
    manager = settings.ConfigManager()
    manager.sync_to_app_config()
    assert settings.config.PARALLEL_INSTANCES == 8
    assert settings.config.STAGGER_DELAY_MIN == settings.config.STAGGER_DELAY_MAX == 0
    assert settings_path.read_bytes() == before
    settings_path.write_text('{"parallel_instances": 3}')
    manager.load()
    manager.sync_to_app_config()
    assert settings.config.PARALLEL_INSTANCES == 3


@pytest.mark.parametrize('content', ['{broken', '[]'])
def test_invalid_settings_stop_instead_of_silently_selecting_a_smaller_pool(settings_path, content):
    settings_path.parent.mkdir()
    settings_path.write_text(content)
    with pytest.raises(settings.ConfigurationError):
        settings.ConfigManager()


@pytest.mark.parametrize('parallel', [0, -1, True, 2.5, '8'])
def test_parallel_instances_requires_a_positive_integer(settings_path, parallel):
    settings_path.parent.mkdir()
    settings_path.write_text(json.dumps({'parallel_instances': parallel}))
    with pytest.raises(settings.ConfigurationError, match='positive integer'):
        settings.ConfigManager().sync_to_app_config()


def test_repository_has_no_second_settings_template():
    root = Path(__file__).resolve().parents[2]
    assert not (root / 'config' / 'settings.example.json').exists()
