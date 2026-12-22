"""
Tests for the FeatureFlags registry and the settings backward-compat shim.

Run:  .venv/Scripts/python.exe -m pytest tests/unit/test_feature_flags.py -q
"""

from __future__ import annotations

from mail_engine.config import FeatureFlags, flags


def test_recovery_flag_defaults_off():
    assert FeatureFlags().recovery_v1 is False


def test_from_env_reads_recovery_flag(monkeypatch):
    monkeypatch.setenv("ENABLE_RECOVERY_V1", "true")
    assert FeatureFlags.from_env().recovery_v1 is True
    monkeypatch.setenv("ENABLE_RECOVERY_V1", "0")
    assert FeatureFlags.from_env().recovery_v1 is False


def test_settings_shim_matches_registry():
    # The settings export must equal the registry value (single source of truth).
    from mail_engine.config import ENABLE_RECOVERY_V1
    assert ENABLE_RECOVERY_V1 == flags.recovery_v1


def test_flags_are_immutable():
    import dataclasses
    import pytest
    with pytest.raises(dataclasses.FrozenInstanceError):
        flags.recovery_v1 = True  # type: ignore[misc]
