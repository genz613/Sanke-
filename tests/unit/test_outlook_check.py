"""Outlook check (desktop/outlook_check.py) offline: fake browser and login, synthetic data, nothing sent."""

import json
from types import SimpleNamespace

import pytest

from desktop import outlook_check
from mail_engine.automation.run_control import RunControl


class _Browser:
    profile_dir = None
    closed = False

    def launch_browser(self):
        return SimpleNamespace(capabilities={"browserVersion": "test"}, current_url="https://outlook.live.com/mail/0/")

    def close_browser(self):
        self.closed = True


def _login(**result):
    res = SimpleNamespace(**{"blocked": False, "needs_verification": False, "verification_kind": None, **result})

    class Login:
        def __init__(self, driver):
            self.result, self.account_blocked, self.needs_verification = res, res.blocked, res.needs_verification

        def outlook_login(self, email, password):
            assert password == "pw"
            return result.get("ok", False)
    return Login


@pytest.mark.parametrize("result, status", [
    ({"blocked": True}, "BLOCKED"),
    ({"ok": False}, "NOT_LOGINED"),
])
def test_failed_sign_in_is_recorded_and_firefox_closed(tmp_path, monkeypatch, result, status):
    monkeypatch.setattr(outlook_check, "firefox_path", lambda: "firefox.exe")
    monkeypatch.setattr("mail_engine.auth.login_checker.Login", _login(**result))
    browser = _Browser()
    report = outlook_check.run_outlook_check("t@example.test", "pw", tmp_path, control=RunControl(),
                                             browser_factory=lambda: browser)
    assert report["recorded_status"] == status and browser.closed and report["sent"] is False
    saved = next((tmp_path / "reports").glob("*/report.json")).read_text(encoding="utf-8")
    assert '"pw"' not in saved and json.loads(saved)["status_in_database"]
    sender_list = (tmp_path / outlook_check.CAMPAIGN / "sender_list.csv").read_text(encoding="utf-8")
    assert "pw" not in sender_list.replace("Password", "")


def test_missing_firefox_stops_before_anything_starts(tmp_path, monkeypatch):
    monkeypatch.setattr(outlook_check, "firefox_path", lambda: None)
    with pytest.raises(outlook_check.FirefoxMissing, match="Install Mozilla Firefox"):
        outlook_check.run_outlook_check("t@example.test", "pw", tmp_path, control=RunControl(),
                                        browser_factory=lambda: pytest.fail("browser must not start"))
