from __future__ import annotations

from dataclasses import dataclass


# File kinds the pipeline knows how to render.
KIND_DOCX = "docx"
KIND_MD = "md"


@dataclass(frozen=True)
class LoadedTemplate:
    """Email template bytes, source metadata and extracted body text."""

    path: str
    kind: str          # KIND_DOCX | KIND_MD
    mtime: float
    data: bytes        # raw DOCX or Markdown file bytes
    text: str          # email body text, extracted at load time


@dataclass(frozen=True)
class RenderedBody:
    """The body handed to the text-only sender.

    ``text`` supplies the message body. ``html`` and ``is_html`` remain accepted
    for existing callers, but MailSender always types text.
    """

    text: str
    html: str
    source: str
    is_html: bool

    @classmethod
    def plain(cls, text: str, source: str = "") -> "RenderedBody":
        """Build a plain-text email body."""
        return cls(text=text, html="", source=source, is_html=False)
