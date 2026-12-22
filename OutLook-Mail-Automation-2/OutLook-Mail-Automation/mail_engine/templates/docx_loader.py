"""
Discover and read email bodies from a campaign's ``Body/`` directory.

DOCX paragraphs are joined as plain text; Markdown files supply their raw text.
ContentManager caches the extracted text for the campaign's sending workers.
"""

from __future__ import annotations

import logging
import os

from .models import KIND_DOCX, KIND_MD, LoadedTemplate

_logger = logging.getLogger(__name__)

# Extensions we know how to render, mapped to their kind tag.
_SUPPORTED = {".docx": KIND_DOCX, ".md": KIND_MD}


class DocxLoader:
    """Discovers and reads DOCX/Markdown templates from a directory."""

    def __init__(self) -> None:
        # python-docx is imported lazily so a pure-Markdown workspace never
        # pays the (heavy) import cost — mirrors the legacy ContentManager.
        self._docx_module = None

    # ------------------------------------------------------------------
    # Discovery
    # ------------------------------------------------------------------
    def discover(self, directory: str) -> list[str]:
        """Return the absolute paths of every renderable template in *directory*.

        Skips Word lock files (``~$*``) and anything with an unknown extension.
        """
        if not os.path.isdir(directory):
            _logger.warning("Templates dir not found: %s", directory)
            return []

        paths = []
        for name in sorted(os.listdir(directory)):
            if name.startswith("~$"):
                continue
            ext = os.path.splitext(name)[1].lower()
            if ext in _SUPPORTED:
                paths.append(os.path.join(directory, name))
        return paths

    # ------------------------------------------------------------------
    # Loading
    # ------------------------------------------------------------------
    def load(self, path: str) -> LoadedTemplate:
        """Read *path* into a :class:`LoadedTemplate` (raw bytes + text + mtime).

        Raises ``OSError`` if the file cannot be read — callers in the pipeline
        catch this and fall back to a plain body.
        """
        ext = os.path.splitext(path)[1].lower()
        kind = _SUPPORTED.get(ext)
        if kind is None:
            raise ValueError(f"Unsupported template type: {path}")

        mtime = os.path.getmtime(path)
        with open(path, "rb") as fh:
            data = fh.read()

        text = self._extract_text(path, kind, data)
        return LoadedTemplate(path=path, kind=kind, mtime=mtime, data=data, text=text)

    # ------------------------------------------------------------------
    # Email body text extraction
    # ------------------------------------------------------------------
    def _extract_text(self, path: str, kind: str, data: bytes) -> str:
        """Extract the plain-text email body typed into Outlook."""
        if kind == KIND_MD:
            # Legacy behaviour: the raw markdown *is* the plain-text body.
            return data.decode("utf-8", errors="replace")

        # DOCX — reproduce ContentManager's paragraph join exactly (\r\n).
        docx = self._get_docx_module()
        if docx is None:
            return ""
        try:
            document = docx.Document(path)
            return "\r\n".join(p.text for p in document.paragraphs)
        except Exception as exc:  # noqa: BLE001 - fallback text is best-effort
            _logger.warning("Plain-text extraction failed for %s: %s", path, exc)
            return ""

    def _get_docx_module(self):
        if self._docx_module is not None:
            return self._docx_module or None
        try:
            import docx  # noqa: PLC0415 - intentional lazy import
            self._docx_module = docx
        except Exception as exc:  # noqa: BLE001
            _logger.warning("python-docx import failed: %s", exc)
            self._docx_module = False
        return self._docx_module or None
