"""Bulk campaigns obtain credentials from sender entities, never the terminal."""

import ast
import builtins
import getpass
from pathlib import Path

import pytest

from mail_engine.automation import campaign_manager
from mail_engine.stats import sender_session


from engine_location import ENGINE
ROOT = ENGINE.parent


def test_production_has_no_terminal_prompts_or_acceptance_probe_imports():
    production = [ROOT / "main.py", *(ROOT / "mail_engine").rglob("*.py")]
    violations = []
    for path in production:
        tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                if any(alias.name == "getpass" or alias.name.startswith("acceptance.")
                       or alias.name == "acceptance" for alias in node.names):
                    violations.append((path, node.lineno, "forbidden import"))
            elif isinstance(node, ast.ImportFrom):
                if node.module == "getpass" or (node.module or "").startswith("acceptance"):
                    violations.append((path, node.lineno, "forbidden import"))
            elif isinstance(node, ast.Call):
                called = node.func
                if (isinstance(called, ast.Name) and called.id in {"input", "getpass"}) or (
                    isinstance(called, ast.Attribute) and called.attr in {"input", "getpass"}
                ):
                    violations.append((path, node.lineno, "terminal prompt"))
    assert violations == []


@pytest.mark.parametrize("activated", [False, True])
def test_account_handler_passes_manager_credentials_to_login_without_prompt(monkeypatch, activated):
    sender_id = 42  # A stable DB entity ID, never a spreadsheet row number.
    credentials = ("sender@example.test", "fixture-password")
    observed = []

    class Manager:
        def get_sender_by_row(self, row):
            assert row == sender_id
            return (*credentials, None, row)

        def mark_sender_not_logined(self, row):
            observed.append(("retryable_login_failure", row))

    class Login:
        account_blocked = False
        needs_verification = False

        def __init__(self, driver):
            pass

        def outlook_login(self, email, password):
            observed.append(("login", email, password))
            return False  # Stop before compose or Send.

    def forbidden_prompt(*args, **kwargs):
        pytest.fail("Production sender login requested terminal credentials")

    monkeypatch.setattr(builtins, "input", forbidden_prompt)
    monkeypatch.setattr(getpass, "getpass", forbidden_prompt)
    monkeypatch.setattr(campaign_manager, "SenderManager", lambda _: Manager())
    monkeypatch.setattr(sender_session, "SessionSenderManager", lambda *_: Manager())
    monkeypatch.setattr(campaign_manager, "Login", Login)

    class Session:
        def stop(self, outcome):
            observed.append(("session_stop", outcome))

    handler = campaign_manager.OutlookHandler(
        driver=object(), sender_excel_path="unused",
        sender_session=Session() if activated else None,
    )
    assert handler.process_account(sender_id) is False
    expected = [("login", *credentials)]
    if activated:
        expected.append(("session_stop", "LOGIN_FAILED"))
    expected.append(("retryable_login_failure", sender_id))
    assert observed == expected
