"""Template loading checks using temporary fixtures, without sending mail."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest
from docx import Document

from mail_engine.templates import DocxLoader
from mail_engine.templates import ContentManager
from mail_engine.config import config


@pytest.fixture
def content_folder(tmp_path, monkeypatch):
    ContentManager.reset_instance()
    monkeypatch.setattr(config, "DATA_DIR", str(tmp_path))
    (tmp_path / "Body").mkdir()
    (tmp_path / "subjects.txt").write_text(" First subject \n\nSecond subject\n", encoding="utf-8")
    yield tmp_path
    ContentManager.reset_instance()


def test_templates_preserve_text_and_load_once_without_html(content_folder, monkeypatch):
    folder = content_folder / "Body"
    doc = Document()
    doc.add_paragraph("Hello café")
    doc.add_paragraph("Second paragraph")
    doc.save(folder / "example.DOCX")
    (folder / "example.md").write_bytes(b"# Heading\nBody text")
    (folder / "~$locked.docx").write_bytes(b"not a document")
    (folder / "ignored.txt").write_text("ignored", encoding="utf-8")
    original_load = DocxLoader.load
    loads = []

    def load(loader, path):
        loads.append(path)
        return original_load(loader, path)

    monkeypatch.setattr(DocxLoader, "load", load)
    manager = ContentManager()
    assert manager.subjects == ["First subject", "Second subject"]
    assert set(manager.templates) == {"Hello café\r\nSecond paragraph", "# Heading\nBody text"}
    assert len(manager.template_bodies) == 2
    assert all(not body.html and not body.is_html for body in manager.template_bodies)
    assert {Path(body.source).name for body in manager.template_bodies} == {"example.DOCX", "example.md"}
    for _ in range(4):
        assert ContentManager() is manager
        assert manager.get_random_template().text in manager.templates
    assert len(loads) == 2


def test_reset_reloads_workspace_and_skips_bad_templates(content_folder, monkeypatch):
    (content_folder / "Body" / "first.md").write_text("First folder", encoding="utf-8")
    first = ContentManager()
    second_folder = content_folder / "second"
    (second_folder / "Body").mkdir(parents=True)
    (second_folder / "Body" / "broken.docx").write_bytes(b"invalid docx")
    (second_folder / "Body" / "empty.md").write_text("  \n", encoding="utf-8")
    (second_folder / "Body" / "second.md").write_text("Second folder", encoding="utf-8")
    ContentManager.reset_instance()
    monkeypatch.setattr(config, "DATA_DIR", str(second_folder))
    second = ContentManager()
    assert not first.is_ready()
    assert second.is_ready()
    assert second.templates == ["Second folder"]
    assert second.get_random_template().text == "Second folder"


def test_concurrent_constructors_wait_for_complete_cache(content_folder, monkeypatch):
    (content_folder / "Body" / "body.md").write_text("Complete body", encoding="utf-8")
    started, release = Event(), Event()
    original_load = DocxLoader.load
    loads = []

    def delayed_load(loader, path):
        loads.append(path)
        started.set()
        assert release.wait(5)
        return original_load(loader, path)

    monkeypatch.setattr(DocxLoader, "load", delayed_load)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(ContentManager)
        try:
            assert started.wait(5)
            second = pool.submit(ContentManager)
            assert not first.done()
        finally:
            release.set()
        a, b = first.result(timeout=5), second.result(timeout=5)
    assert a is b
    assert b.wait_until_ready(0)
    assert b.templates == ["Complete body"]
    assert len(loads) == 1
