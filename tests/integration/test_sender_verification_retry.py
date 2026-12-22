"""Regression tests for retrying manually verified sender accounts."""

from __future__ import annotations

import pytest

from mail_engine.automation.batch_queue import MultiBrowserWorker
from mail_engine.sender import SenderManager, SenderStatus
from mail_engine.stats import DatabaseManager
from mail_engine.config import config


@pytest.fixture
def sender_manager(tmp_path, monkeypatch):
    """Give each test an isolated sender database and active folder."""
    DatabaseManager.reset_instance()
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "automation.db"))
    monkeypatch.setattr(config, "ACTIVE_FOLDER", "campaign-a")

    manager = SenderManager()
    yield manager

    DatabaseManager.reset_instance()


def _insert_sender(manager, email, status, original_row, folder="campaign-a"):
    from mail_engine.stats.campaigns import ensure_campaign
    campaign_id = ensure_campaign(manager.db.connection_manager.get_conn(), folder)
    return manager.db.execute(
        """
        INSERT INTO senders (email, password, status, rounds_completed, original_row, folder, campaign_id)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (email, "password", status, 0, original_row, folder, campaign_id),
    )


def _status_by_row(manager):
    return {
        item["original_row"]: item["status"]
        for item in manager.db.fetch_all("SELECT original_row, status FROM senders ORDER BY original_row")
    }


def test_requeue_verified_senders_restores_only_marked_active_folder_rows(sender_manager):
    first_id = _insert_sender(sender_manager, "needs-one@example.test", SenderStatus.NEED_VERIFICATION, 2)
    pending_id = _insert_sender(sender_manager, "pending@example.test", SenderStatus.PENDING, 3)
    _insert_sender(sender_manager, "blocked@example.test", SenderStatus.BLOCKED, 4)
    second_id = _insert_sender(sender_manager, "needs-two@example.test", SenderStatus.NEED_VERIFICATION, 5)
    failed_id = _insert_sender(sender_manager, "failed@example.test", SenderStatus.FAILED, 6)
    _insert_sender(
        sender_manager,
        "other-folder@example.test",
        SenderStatus.NEED_VERIFICATION,
        7,
        folder="campaign-b",
    )

    assert sender_manager.requeue_verified_senders() == [first_id, second_id]

    statuses = _status_by_row(sender_manager)
    assert statuses[2] == SenderStatus.PENDING
    assert statuses[5] == SenderStatus.PENDING
    assert statuses[3] == SenderStatus.PENDING
    assert statuses[4] == SenderStatus.BLOCKED
    assert statuses[6] == SenderStatus.FAILED
    assert statuses[7] == SenderStatus.NEED_VERIFICATION

    # Requeued verification rows and existing FAILED rows use the bounded
    # normal retry queue; BLOCKED and unconfirmed verification rows do not.
    assert set(sender_manager.get_pending_rows()) == {first_id, pending_id, second_id, failed_id}


def test_requeue_verified_senders_can_target_specific_rows(sender_manager):
    _insert_sender(sender_manager, "first@example.test", SenderStatus.NEED_VERIFICATION, 2)
    second_id = _insert_sender(sender_manager, "second@example.test", SenderStatus.NEED_VERIFICATION, 5)
    _insert_sender(sender_manager, "pending@example.test", SenderStatus.PENDING, 9)

    assert sender_manager.requeue_verified_senders([second_id, second_id, 999]) == [second_id]

    statuses = _status_by_row(sender_manager)
    assert statuses[2] == SenderStatus.NEED_VERIFICATION
    assert statuses[5] == SenderStatus.PENDING
    assert statuses[9] == SenderStatus.PENDING


def test_requeue_verified_senders_rejects_non_row_input(sender_manager):
    with pytest.raises(ValueError, match="original-row"):
        sender_manager.requeue_verified_senders(["not-a-row"])


def test_retry_worker_preserves_a_verification_status_reached_again():
    class VerificationSender:
        def __init__(self):
            self.mark_failed_calls = []

        def get_sender_by_row(self, row):
            return "sender@example.test", "password", SenderStatus.NEED_VERIFICATION, row

        def mark_sender_failed(self, row):
            self.mark_failed_calls.append(row)

    sender = VerificationSender()
    worker = MultiBrowserWorker("firefox", [], worker_id=1, is_retry=True)

    worker._mark_retry_failed(42, "[test]", sender)

    assert sender.mark_failed_calls == []
