"""Pure text/URL/exception sanitizers used by Failed Checker.

Nothing here touches a browser, the database or the filesystem. Every function
is total: it returns a safe string for any input and never raises.
"""

from __future__ import annotations

import os
import re
from urllib.parse import parse_qsl, urlsplit

REDACTED = "<redacted>"

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+'\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+")
# Long opaque runs (tokens, session ids, message ids, hashes, base64 blobs).
_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])(?=[A-Za-z0-9_\-+/=.]*\d)[A-Za-z0-9_\-+/=]{24,}(?![A-Za-z0-9])")
_UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_SECRET_ASSIGN_RE = re.compile(
    r"(?i)\b(pass(?:word|wd)?|pwd|token|secret|session(?:id)?|sid|cookie|auth(?:orization)?|"
    r"bearer|code|ticket|key|login_hint|loginfmt|passwd)\b(\s*[=:]\s*)([^\s&;,\"']+)"
)
_URL_RE = re.compile(r"https?://[^\s\"'<>)\]]+", re.IGNORECASE)
# 24+ chars with a digit, or 16+ chars with 3+ digits: ids/tokens, not words like oauth20_authorize.srf
_PATH_SECRET_SEGMENT_RE = re.compile(
    r"^(?:(?=.*\d)[A-Za-z0-9_\-+=%.]{24,}|(?=(?:.*\d){3})[A-Za-z0-9_\-+=%.]{16,})$")
_PHONE_RE = re.compile(r"(?<!\d)\+?\d[\d\s().\-]{8,}\d(?!\d)")

MAX_TEXT = 500


def redact_emails(text: str) -> str:
    return _EMAIL_RE.sub(REDACTED, text)


def sanitize_text(value, max_len: int = MAX_TEXT) -> str:
    """Redact emails, secrets, tokens and phone numbers from free text."""
    try:
        text = "" if value is None else str(value)
        text = _EMAIL_RE.sub(REDACTED, text)
        text = _SECRET_ASSIGN_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}", text)
        text = _UUID_RE.sub(REDACTED, text)
        text = _TOKEN_RE.sub(REDACTED, text)
        text = _PHONE_RE.sub(REDACTED, text)
        text = " ".join(text.split())
        if len(text) > max_len:
            text = text[:max_len] + "…"
        return text
    except Exception:
        return REDACTED


def sanitize_url(url) -> str:
    """Keep scheme/host/path shape; drop credentials, query values and fragment.

    Query parameter *names* are kept (they describe the page) but every value is
    replaced. The fragment is dropped entirely because OAuth style redirects put
    tokens there. Path segments that look like ids/tokens/emails are replaced.
    """
    try:
        raw = "" if url is None else str(url).strip()
        if not raw:
            return ""
        parts = urlsplit(raw)
        if not parts.scheme:
            return sanitize_text(raw, 300)
        if parts.scheme.lower() in ("data", "javascript", "blob", "about", "file"):
            # No host/path worth keeping and the body may hold secrets.
            return f"{parts.scheme.lower()}:{REDACTED}" if parts.scheme.lower() != "about" else raw[:60]
        host = (parts.hostname or "").lower()
        port = f":{parts.port}" if parts.port else ""
        segments = []
        for seg in parts.path.split("/"):
            if not seg:
                segments.append(seg)
            elif "@" in seg or _PATH_SECRET_SEGMENT_RE.match(seg) or _UUID_RE.fullmatch(seg):
                segments.append(REDACTED)
            else:
                segments.append(sanitize_text(seg, 80))
        path = "/".join(segments)
        query = ""
        if parts.query:
            names = []
            for name, _ in parse_qsl(parts.query, keep_blank_values=True):
                clean = re.sub(r"[^A-Za-z0-9_.\-\[\]]", "", name)[:40]
                if clean:
                    names.append(f"{clean}={REDACTED}")
            query = "?" + "&".join(names) if names else ""
        fragment = "#" + REDACTED if parts.fragment else ""
        return f"{parts.scheme.lower()}://{host}{port}{path}{query}{fragment}"
    except Exception:
        return REDACTED


def sanitize_free_text_with_urls(value, max_len: int = MAX_TEXT) -> str:
    """Sanitize text and run any embedded URLs through sanitize_url first."""
    try:
        text = "" if value is None else str(value)
        text = _URL_RE.sub(lambda m: sanitize_url(m.group(0)), text)
        return sanitize_text(text, max_len)
    except Exception:
        return REDACTED


def sanitize_exception_message(exc: BaseException | None, max_len: int = MAX_TEXT) -> str:
    """Selenium messages embed driver stack traces; keep only the first part."""
    if exc is None:
        return ""
    try:
        message = str(exc)
        for marker in ("Stacktrace:", "Stack trace:", "\nStacktrace"):
            cut = message.find(marker)
            if cut != -1:
                message = message[:cut]
        return sanitize_free_text_with_urls(message, max_len)
    except Exception:
        return REDACTED


def relative_source_path(path: str, project_root: str) -> str:
    """Return *path* relative to the project root so user/profile names never leak."""
    try:
        absolute = os.path.abspath(path)
        root = os.path.abspath(project_root)
        if os.path.commonpath([absolute, root]) == root:
            return os.path.relpath(absolute, root).replace("\\", "/")
        return os.path.basename(absolute)
    except Exception:
        return os.path.basename(str(path))
