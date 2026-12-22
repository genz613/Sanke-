"""The engine resolves every campaign input from the root Automation.exe authorized. Synthetic files only."""

import pytest
from docx import Document

from mail_engine.config import AppConfig, config
from mail_engine.templates import ContentManager


@pytest.fixture
def root(tmp_path):
    camp = tmp_path / "D" / "BotWorkspace" / "Campaign 1"
    (camp / "Body").mkdir(parents=True)
    (camp / "Attachments").mkdir()
    (camp / "sender_list.xlsx").write_bytes(b"PK\x03\x04synthetic")
    (camp / "recipient_list.csv").write_text("email\nrcpt@example.test\n", encoding="utf-8")
    (camp / "subjects.txt").write_text("Synthetic subject\n", encoding="utf-8")
    doc = Document()
    doc.add_paragraph("Synthetic body")
    doc.save(camp / "Body" / "body.docx")
    (camp / "Attachments" / "note.pdf").write_bytes(b"%PDF-synthetic")
    yield camp.parent
    config.set_workspace_root(None)
    ContentManager.reset_instance()


def test_paths_resolve_inside_the_authorized_root(root, tmp_path):
    cfg = AppConfig()
    cfg.BASE_DIR = str(tmp_path / "install")              # the install folder is not consulted
    cfg.set_workspace_root(root)
    cfg.set_active_folder("Campaign 1")
    camp = root / "Campaign 1"
    assert cfg.workspace_root() == str(root) and cfg.DATA_DIR == str(camp)
    assert cfg.SENDER_EXCEL_PATH == str(camp / "sender_list.xlsx")       # format detected
    assert cfg.RECIPIENT_EXCEL_PATH == str(camp / "recipient_list.csv")
    assert cfg.DB_PATH == str(camp / "automation.db")
    assert cfg.TEMPLATES_DIR == str(camp / "Body") and cfg.ATTACHMENTS_DIR == str(camp / "Attachments")


def test_default_root_is_unchanged_without_configuration(tmp_path, monkeypatch):
    monkeypatch.delenv("AUTOMATION_WORKSPACE_ROOT", raising=False)
    cfg = AppConfig()
    cfg.BASE_DIR = str(tmp_path)
    cfg.set_active_folder("Bingo")
    assert cfg.DATA_DIR == str(tmp_path / "workspace" / "Bingo")


def test_environment_variable_sets_the_root(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOMATION_WORKSPACE_ROOT", str(tmp_path / "R"))
    cfg = AppConfig()
    cfg.set_active_folder("X")
    assert cfg.DATA_DIR == str(tmp_path / "R" / "X")


def test_subjects_and_bodies_load_from_the_authorized_root(root):
    config.set_workspace_root(root)
    config.set_active_folder("Campaign 1")
    ContentManager.reset_instance()
    cm = ContentManager()
    assert cm.wait_until_ready(5)
    assert cm.subjects == ["Synthetic subject"]
    assert cm.templates == ["Synthetic body"]
