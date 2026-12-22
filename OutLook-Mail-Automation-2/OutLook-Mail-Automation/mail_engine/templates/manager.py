"""Thread-safe subject and body cache for the send_keys mailing path.

Templates are loaded once per workspace. The readiness event publishes the
complete cache to other workers; resetting it forces a reload for the next folder.
"""

import logging
import os
import random
import threading

from .docx_loader import DocxLoader
from .models import RenderedBody
from mail_engine.config import config

_logger = logging.getLogger(__name__)


class ContentManager:
    """Cache template text without building unused HTML or embedded images."""

    _instance: "ContentManager | None" = None
    _lock = threading.Lock()

    def __new__(cls, *args, **kwargs):
        with cls._lock:
            if cls._instance is None:
                inst = super().__new__(cls)
                inst._ready = threading.Event()
                cls._instance = inst
            return cls._instance

    def __init__(self) -> None:
        if self._ready.is_set():
            return
        with self._lock:
            if self._ready.is_set():
                return
            self.data_dir = config.DATA_DIR
            self.templates_dir = os.path.join(self.data_dir, "Body")
            self.subjects: list[str] = []
            self.templates: list[str] = []
            self.template_bodies: list[RenderedBody] = []
            self._load_subjects()
            self._load_templates()
            self._ready.set()

    @classmethod
    def reset_instance(cls) -> None:
        """Discard cached content between workspace folders."""
        with cls._lock:
            if cls._instance is not None:
                cls._instance._ready.clear()
                cls._instance = None

    def wait_until_ready(self, timeout: float | None = 30.0) -> bool:
        return self._ready.wait(timeout=timeout)

    def is_ready(self) -> bool:
        return self._ready.is_set()

    def get_random_subject(self) -> str:
        return random.choice(self.subjects) if self.subjects else "Invoice Update"

    def get_random_body(self) -> str:
        return random.choice(self.templates) if self.templates else "Please find attached the invoice."

    def get_random_template(self) -> RenderedBody:
        """Keep the sender's existing value-object interface, with text only."""
        if self.template_bodies:
            return random.choice(self.template_bodies)
        return RenderedBody.plain(self.get_random_body())

    def _load_subjects(self) -> None:
        if not os.path.isdir(self.data_dir):
            _logger.warning("Data directory not found: %s", self.data_dir)
            return
        for name in sorted(os.listdir(self.data_dir)):
            if not name.endswith(".txt"):
                continue
            try:
                with open(os.path.join(self.data_dir, name), encoding="utf-8") as source:
                    self.subjects.extend(line.strip() for line in source if line.strip())
            except (OSError, UnicodeError) as exc:
                _logger.warning("Error reading subjects from %s: %s", name, exc)
        if not self.subjects:
            _logger.warning("No subjects found in .txt files in %s", self.data_dir)

    def _load_templates(self) -> None:
        loader = DocxLoader()
        for path in loader.discover(self.templates_dir):
            try:
                loaded = loader.load(path)
                if loaded.text.strip():
                    self.templates.append(loaded.text)
                    self.template_bodies.append(RenderedBody.plain(loaded.text, source=path))
            except Exception as exc:
                # One unreadable template must not prevent loading the others.
                _logger.warning("Error reading template %s: %s", path, exc)
