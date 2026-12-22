"""Regression coverage for Outlook overlay checks between messages."""

from mail_engine.automation import sender_worker
from mail_engine.automation.sender_worker import MailSender
from mail_engine.config import config


def test_sender_uses_shared_scoped_overlay_handler():
    sender = MailSender.__new__(MailSender)
    sender.loc = object()
    calls = []

    class Utils:
        def dismiss_known_overlays(self, loc):
            calls.append(loc)
            return True

    sender.utils = Utils()
    assert sender._handle_unexpected_modal() is True
    assert calls == [sender.loc]


class FakeRecipientManager:
    def __init__(self) -> None:
        self.status_updates = []

    def get_batch_recipients_payload(self, batch_size, sender_row):
        return "recipient@example.test", [f"batch-{len(self.status_updates) + 1}"]

    def update_batch_status(self, rows, status):
        self.status_updates.append(status)


class FakeContentManager:
    def get_random_subject(self):
        return "Subject"

    def get_random_template(self):
        return "Body"


def test_modal_is_checked_before_every_new_mail(monkeypatch):
    monkeypatch.setattr(config, "EMAIL_DELAY_SECONDS", 0)
    def fake_randint(low, high):
        if (low, high) == (7, 7):
            return 7
        if (low, high) == (1, 1):
            return 1
        raise AssertionError(f"unexpected randint range: {(low, high)}")

    monkeypatch.setattr(sender_worker.random, "randint", fake_randint)
    monkeypatch.setattr(config, "EMAILS_PER_ACCOUNT_MIN", 7)
    monkeypatch.setattr(config, "EMAILS_PER_ACCOUNT_MAX", 7)
    monkeypatch.setattr(config, "BCC_PER_EMAIL_MIN", 1)
    monkeypatch.setattr(config, "BCC_PER_EMAIL_MAX", 1)

    sender = MailSender.__new__(MailSender)
    sender._recovery_enabled = False
    sender.recipient_mgr = FakeRecipientManager()
    sender.content_mgr = FakeContentManager()
    sender.sender_excel_mgr = None
    sender.sender_row = 1
    sender.current_email = "sender@example.test"
    sender.to_email_id = ""
    sender._is_driver_alive = lambda: True
    sender._compose_and_send = lambda *args, **kwargs: True

    checks = []

    def record_modal_check():
        checks.append(sender.recipient_mgr.status_updates.count("USED"))
        return False

    sender._handle_unexpected_modal = record_modal_check

    assert sender.send_process() == (True, 7)
    assert checks == [0, 1, 2, 3, 4, 5, 6]
