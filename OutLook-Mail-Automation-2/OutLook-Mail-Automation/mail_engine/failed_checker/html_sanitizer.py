"""Turn a live page source into an inert, privacy-safe structural skeleton.

The output is built *only* from an allow-list: tag names plus a fixed set of
structural attributes. It never contains scripts, styles, external resource
references, form values, cookies, hrefs/srcs, or the text of regions that can
hold mail content (message bodies, recipient wells, message lists, account
widgets). Remaining visible UI text is kept (truncated, with emails/tokens
redacted) because labels such as button captions are the diagnostic evidence.

Nothing here talks to a browser.
"""

from __future__ import annotations

import html
import re
from html.parser import HTMLParser

from .sanitize import REDACTED, _TOKEN_RE, redact_emails, sanitize_text

VOID_TAGS = frozenset(
    "area base br col embed hr img input link meta param source track wbr".split()
)
# Element + everything inside is dropped.
DROP_TAGS = frozenset(
    "script style noscript template head object embed applet link meta canvas audio video".split()
)
# Replaced by a placeholder; contents never kept (cross-document / vector noise).
PLACEHOLDER_TAGS = frozenset({"iframe", "frame", "svg", "math"})

KEPT_ATTRS = frozenset({
    "id", "class", "role", "title", "type", "name", "alt", "for", "placeholder",
    "aria-label", "aria-hidden", "aria-expanded", "aria-disabled", "aria-modal",
    "aria-haspopup", "aria-checked", "aria-selected", "aria-live", "aria-busy",
    "disabled", "hidden", "readonly", "required", "data-testid", "data-test-id",
    "data-automation-id", "data-app-section", "data-is-focusable",
})
# Attributes that can carry human-entered or message-derived text.
TEXTY_ATTRS = frozenset({"title", "alt", "placeholder", "aria-label"})

_SENSITIVE_LABEL_RE = re.compile(
    r"message\s*body|message\s*text|reading\s*pane|account\s*manager|signed\s*in|"
    r"sign\s*out|profile|^\s*(to|cc|bcc|from)\b|recipient|subject",
    re.IGNORECASE,
)
_SENSITIVE_ID_RE = re.compile(r"mecontrol|accountmanager|toWell|ccwell|bccwell", re.IGNORECASE)
_SUPPRESS_ROLES = frozenset({"textbox", "document", "article", "option", "listitem",
                             "row", "gridcell", "cell"})
_TEXT_REDACT_MARK = "[redacted text]"

MAX_ELEMENTS = 4000
MAX_DEPTH = 60
MAX_TEXT_NODE = 120
MAX_OUTPUT_BYTES = 1_500_000


class _Frame:
    __slots__ = ("tag", "emitted", "suppress", "skip", "text_marked")

    def __init__(self, tag, emitted, suppress, skip):
        self.tag = tag
        self.emitted = emitted
        self.suppress = suppress
        self.skip = skip
        self.text_marked = False


class _SkeletonBuilder(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.stack: list[_Frame] = []
        self.count = 0
        self.size = 0
        self.truncated = False
        self.redacted_regions = 0

    # -- helpers ---------------------------------------------------------
    def _write(self, chunk: str) -> None:
        self.size += len(chunk)
        if self.size > MAX_OUTPUT_BYTES:
            self.truncated = True
            return
        self.out.append(chunk)

    def _in_skip(self) -> bool:
        return any(f.skip for f in self.stack)

    def _in_suppress(self) -> bool:
        return bool(self.stack) and self.stack[-1].suppress

    @staticmethod
    def _is_sensitive_region(tag, attrs) -> bool:
        if tag == "textarea":
            return True
        if "contenteditable" in attrs and str(attrs["contenteditable"] or "").lower() != "false":
            return True
        role = (attrs.get("role") or "").lower()
        if role in _SUPPRESS_ROLES:
            return True
        label = attrs.get("aria-label") or ""
        if label and _SENSITIVE_LABEL_RE.search(label):
            return True
        if _SENSITIVE_ID_RE.search(attrs.get("id") or ""):
            return True
        return False

    def _render_attrs(self, attrs, suppress) -> str:
        parts = []
        for name, raw in attrs.items():
            name = name.lower()
            if name not in KEPT_ATTRS:
                continue
            value = "" if raw is None else str(raw)
            if suppress and name in TEXTY_ATTRS:
                continue
            if name in TEXTY_ATTRS:
                value = sanitize_text(value, 160)
            elif suppress and name in ("id", "class", "name", "for"):
                value = redact_emails(value)
                value = _TOKEN_RE.sub(REDACTED, value)[:200]
            else:
                value = redact_emails(value)[:200]
            if value == "":
                parts.append(f" {name}")
            else:
                parts.append(f' {name}="{html.escape(value, quote=True)}"')
        return "".join(parts)

    # -- parser callbacks ------------------------------------------------
    def handle_starttag(self, tag, attrs_list):
        tag = tag.lower()
        attrs = {k.lower(): v for k, v in attrs_list}
        if self._in_skip():
            if tag not in VOID_TAGS:
                self.stack.append(_Frame(tag, False, False, True))
            return
        if tag in DROP_TAGS:
            if tag not in VOID_TAGS:
                self.stack.append(_Frame(tag, False, False, True))
            return
        if tag == "input" and (attrs.get("type") or "").lower() == "hidden":
            return
        if self.count >= MAX_ELEMENTS or len(self.stack) >= MAX_DEPTH:
            self.truncated = True
            if tag not in VOID_TAGS:
                self.stack.append(_Frame(tag, False, False, True))
            return
        self.count += 1
        parent_suppress = self._in_suppress()
        if tag in PLACEHOLDER_TAGS:
            safe = {k: v for k, v in attrs.items() if k in ("id", "class", "title", "name", "role")}
            self._write(f"<{tag}{self._render_attrs(safe, parent_suppress)}><!-- {tag} content not captured -->")
            if tag not in VOID_TAGS:
                self.stack.append(_Frame(tag, True, True, True))
            return
        sensitive = self._is_sensitive_region(tag, attrs)
        suppress = parent_suppress or sensitive
        if sensitive and not parent_suppress:
            self.redacted_regions += 1
        self._write(f"<{tag}{self._render_attrs(attrs, suppress)}>")
        if tag not in VOID_TAGS:
            self.stack.append(_Frame(tag, True, suppress, False))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag.lower() not in VOID_TAGS:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in VOID_TAGS:
            return
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index].tag == tag:
                while len(self.stack) > index:
                    frame = self.stack.pop()
                    if frame.emitted:
                        self._write(f"</{frame.tag}>")
                return

    def handle_data(self, data):
        if not self.stack or self._in_skip():
            return
        text = " ".join(data.split())
        if not text:
            return
        top = self.stack[-1]
        if top.suppress:
            if not top.text_marked:
                top.text_marked = True
                self._write(_TEXT_REDACT_MARK)
            return
        self._write(html.escape(sanitize_text(text, MAX_TEXT_NODE), quote=False))

    def handle_comment(self, data):
        return

    def handle_decl(self, decl):
        return

    def handle_pi(self, data):
        return


def sanitize_page_source(page_source) -> tuple[str, dict]:
    """Return ``(skeleton_html, stats)``; never raises."""
    try:
        builder = _SkeletonBuilder()
        builder.feed("" if page_source is None else str(page_source))
        builder.close()
        while builder.stack:
            frame = builder.stack.pop()
            if frame.emitted:
                builder._write(f"</{frame.tag}>")
        stats = {
            "elements": builder.count,
            "redacted_regions": builder.redacted_regions,
            "truncated": builder.truncated,
        }
        return "".join(builder.out), stats
    except Exception as exc:  # parser bug on hostile markup: keep nothing rather than leak
        return "", {"elements": 0, "redacted_regions": 0, "truncated": False,
                    "error": type(exc).__name__}


# ---------------------------------------------------------------------------
# Report rendering (all values escaped; no script, no external resources)
# ---------------------------------------------------------------------------
_REPORT_CSS = (
    "body{font:13px/1.4 Consolas,monospace;margin:16px;color:#111}"
    "h1{font-size:16px}h2{font-size:14px;margin-top:20px;border-bottom:1px solid #ccc}"
    "table{border-collapse:collapse}td,th{border:1px solid #ccc;padding:2px 6px;"
    "vertical-align:top;text-align:left}pre{white-space:pre-wrap;word-break:break-all;"
    "background:#f6f6f6;padding:8px}"
)


def _e(value) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _render_value(value) -> str:
    if isinstance(value, dict):
        rows = "".join(f"<tr><th>{_e(k)}</th><td>{_render_value(v)}</td></tr>" for k, v in value.items())
        return f"<table>{rows}</table>"
    if isinstance(value, (list, tuple)):
        if not value:
            return "<em>none</em>"
        return "<ol>" + "".join(f"<li>{_render_value(v)}</li>" for v in value) + "</ol>"
    return _e(value)


def render_report(sections: list[tuple[str, object]], skeleton: str | None) -> str:
    """Build the final inert metadata.html document."""
    body = ["<h1>Failed Checker diagnostic (inert, sanitized)</h1>"]
    for title, content in sections:
        body.append(f"<h2>{_e(title)}</h2>{_render_value(content)}")
    if skeleton is not None:
        body.append("<h2>Sanitized DOM skeleton (escaped source)</h2>")
        body.append(f'<pre id="sanitized-dom">{_e(skeleton)}</pre>')
    return (
        "<!DOCTYPE html>\n<html><head><meta charset=\"utf-8\">"
        "<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; style-src 'unsafe-inline'\">"
        "<title>Failed Checker diagnostic</title>"
        f"<style>{_REPORT_CSS}</style></head><body>{''.join(body)}</body></html>\n"
    )
