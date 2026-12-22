"""No-Send probes stay separate from campaign scheduling and submission."""

from types import SimpleNamespace

import pytest

from acceptance import compose_chip_probe, login_acceptance_probe


def _fake_browser(monkeypatch, events):
    import mail_engine.browser.browser_manager as browser_module

    class Browser:
        def __init__(self, **options):
            events.append(("browser_options", options))

        def launch_browser(self):
            events.append("launch")
            return object()

        def close_browser(self):
            events.append("close")

    monkeypatch.setattr(browser_module, "BrowserManager", Browser)


def _fake_login(monkeypatch, events, *, success=True):
    import mail_engine.auth as auth_module

    class Login:
        def __init__(self, driver):
            self.result = SimpleNamespace(as_telemetry=lambda: {
                "outcome": "SUCCESS" if success else "NEED_VERIFICATION",
                "engine": "state", "detail": "EMAIL -> PASSWORD -> MAILBOX"
            })

        def outlook_login(self, email, password):
            events.append(("login", email, password))
            return success

    monkeypatch.setattr(auth_module, "Login", Login)


def test_login_probe_opens_one_browser_and_restores_mode(monkeypatch):
    from mail_engine.config import config

    events = []
    _fake_browser(monkeypatch, events)
    _fake_login(monkeypatch, events)
    original_mode = config.LOGIN_NAVIGATION_MODE

    result = login_acceptance_probe.run(
        "sender@example.test", "secret", inspect=lambda _: "NO"
    )

    assert result == {
        "sender": "sender@example.test",
        "state_mode_selected": True,
        "transition_trace": "EMAIL -> PASSWORD -> MAILBOX",
        "final_classification": "SUCCESS",
        "mailbox_reached": True,
        "verification_or_block_encountered": False,
        "unexpected_click": False,
    }
    assert [event for event in events if event == "launch"] == ["launch"]
    assert events[-1] == "close"
    assert config.LOGIN_NAVIGATION_MODE == original_mode


def test_login_probe_records_verification_without_opening_compose(monkeypatch):
    events = []
    _fake_browser(monkeypatch, events)
    _fake_login(monkeypatch, events, success=False)

    result = login_acceptance_probe.run(
        "sender@example.test", "secret", inspect=lambda _: "NO"
    )

    assert result["final_classification"] == "NEED_VERIFICATION"
    assert result["mailbox_reached"] is False
    assert result["verification_or_block_encountered"] is True
    assert events[-1] == "close"
    assert "compose" not in events


def test_login_probe_rejects_invalid_sender_before_browser(monkeypatch):
    events = []
    _fake_browser(monkeypatch, events)
    with pytest.raises(ValueError, match="valid dedicated"):
        login_acceptance_probe.run("not-an-email", "secret", inspect=lambda _: "NO")
    assert events == []


def test_login_cli_rejects_placeholder_before_password_prompt(monkeypatch):
    monkeypatch.setattr(
        login_acceptance_probe, "getpass",
        lambda _: pytest.fail("Password prompt must not run for a placeholder"),
    )
    with pytest.raises(SystemExit) as exc:
        login_acceptance_probe.main(["TEST_SENDER_EMAIL"])
    assert exc.value.code == 2


def test_chip_probe_uses_recipient_fill_without_send(monkeypatch):
    from mail_engine.config import config
    import mail_engine.automation.sender_worker as sender_module

    events = []
    _fake_browser(monkeypatch, events)
    _fake_login(monkeypatch, events)

    class Composer:
        def _start_new_mail(self):
            events.append("compose")
            return True

        def _fill_recipient_field(self, field, address):
            events.append((field, address))
            return True

    monkeypatch.setattr(sender_module, "MailSender", Composer)
    answers = iter(("SEEN", "PASS", "DISCARDED"))
    original_mode = config.LOGIN_NAVIGATION_MODE

    assert compose_chip_probe.run(
        "sender@example.test", "secret", "old-to@example.test", "old-bcc@example.test",
        "new-to@example.test", "new-bcc@example.test", inspect=lambda _: next(answers)
    )
    assert events == [
        ("browser_options", {"browser_name": "firefox", "headless": False, "instance_id": 901}),
        "launch", ("login", "sender@example.test", "secret"), "compose",
        ("TO_FIELD", "old-to@example.test"), ("BCC_FIELD", "old-bcc@example.test"),
        ("TO_FIELD", "new-to@example.test"), ("BCC_FIELD", "new-bcc@example.test"),
        "close",
    ]
    assert config.LOGIN_NAVIGATION_MODE == original_mode


def test_chip_probe_send_capability_is_disabled(monkeypatch):
    import mail_engine.automation.sender_worker as sender_module

    events = []
    _fake_browser(monkeypatch, events)
    _fake_login(monkeypatch, events)

    class Composer:
        def _start_new_mail(self):
            return True

        def _fill_recipient_field(self, field, address):
            self._click_send(timeout=1)
            return True

    monkeypatch.setattr(sender_module, "MailSender", Composer)
    with pytest.raises(RuntimeError, match="cannot invoke Send"):
        compose_chip_probe.run(
            "sender@example.test", "secret", "old-to@example.test", "old-bcc@example.test",
            "new-to@example.test", "new-bcc@example.test", inspect=lambda _: "DISCARDED"
        )
    assert events[-1] == "close"


def test_chip_probe_cannot_resolve_known_send_locators(monkeypatch):
    import mail_engine.automation.sender_worker as sender_module

    events = []
    _fake_browser(monkeypatch, events)
    _fake_login(monkeypatch, events)

    class Composer:
        def _start_new_mail(self):
            return True

        def _fill_recipient_field(self, field, address):
            self.loc.get_locators("SEND_BUTTON")
            return True

    monkeypatch.setattr(sender_module, "MailSender", Composer)
    with pytest.raises(RuntimeError, match="cannot resolve a Send control"):
        compose_chip_probe.run(
            "sender@example.test", "secret", "old-to@example.test", "old-bcc@example.test",
            "new-to@example.test", "new-bcc@example.test", inspect=lambda _: "DISCARDED"
        )
    assert events[-1] == "close"


def test_chip_probe_rejects_duplicate_addresses_before_browser(monkeypatch):
    events = []
    _fake_browser(monkeypatch, events)
    with pytest.raises(ValueError, match="distinct"):
        compose_chip_probe.run(
            "sender@example.test", "secret", "old@example.test", "old@example.test",
            "new-to@example.test", "new-bcc@example.test"
        )
    assert events == []
