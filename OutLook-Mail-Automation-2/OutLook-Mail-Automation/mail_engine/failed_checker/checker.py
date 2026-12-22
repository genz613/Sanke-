"""Failed Checker — diagnostic-only evidence collector for unresolved browser failures.

It is called by existing code *immediately before* a failure-driven browser
cleanup and writes, per failure incident, one folder under ``<project>/Failed``::

    Failed/<YYYY-MM-DD_HH-MM-SS>_<id>/
        screenshot.png   privacy-redacted viewport (omitted + reason if unsafe)
        link.txt         sanitized URL, title, stage, exception, source location, statuses
        metadata.html    inert, sanitized structural evidence (no scripts / resources)

Contract:
  * It never clicks, types, scrolls, reloads, switches frames or retries.
  * It never raises: ``capture_failure`` swallows every ``Exception``.
  * Each collector (URL, screenshot, HTML, element probes) is independent and
    bounded by its own timeout, so a hung/dead browser cannot hang the caller.
  * It never decides anything about the automation; the caller proceeds with its
    original cleanup and failure handling regardless of the outcome.
"""

from __future__ import annotations

import io
import logging
import os
import secrets
import threading
import time
import traceback
import weakref
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable, Sequence

from mail_engine.utils.path_helper import get_base_dir, get_runtime_dir

from . import browser_probes
from .html_sanitizer import render_report, sanitize_page_source
from .sanitize import (
    REDACTED,
    relative_source_path,
    sanitize_exception_message,
    sanitize_free_text_with_urls,
    sanitize_text,
    sanitize_url,
)

log = logging.getLogger(__name__)

DISABLE_ENV = "FAILED_CHECKER_DISABLED"
FAILED_DIR_NAME = "Failed"
_DEDUPE_ATTR = "_failed_checker_incident"

DEFAULT_TIMEOUTS = {"url": 3.0, "screenshot": 8.0, "source": 8.0, "probe": 5.0}
MAX_SELECTORS = 6
MAX_MATCHES_PER_SELECTOR = 3

_claim_lock = threading.Lock()
_fallback_marks: "weakref.WeakKeyDictionary[object, str]" = weakref.WeakKeyDictionary()


@dataclass
class CaptureResult:
    folder: Path | None = None
    duplicate: bool = False
    skipped: str = ""
    screenshot: str = "not attempted"
    link: str = "not attempted"
    metadata: str = "not attempted"
    details: dict = field(default_factory=dict)


# ---------------------------------------------------------------------------
# bounded execution
# ---------------------------------------------------------------------------
def _bounded(fn: Callable[[], object], timeout: float):
    """Run *fn* in a daemon thread. Returns ``(ok, value_or_error_text)``."""
    box: dict = {}

    def runner():
        try:
            box["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 - recorded, never propagated
            box["error"] = exc

    thread = threading.Thread(target=runner, name="failed-checker-probe", daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        return False, f"timed out after {timeout:g}s"
    if "error" in box:
        exc = box["error"]
        return False, f"{type(exc).__name__}: {sanitize_exception_message(exc, 200)}"
    return True, box.get("value")


# ---------------------------------------------------------------------------
# screenshot redaction
# ---------------------------------------------------------------------------
def _redact_png(png: bytes, spec: dict) -> bytes:
    """Black out sensitive rectangles. Raises if redaction cannot be done safely."""
    from PIL import Image, ImageDraw  # Pillow is a project dependency

    width_css = float(spec.get("w") or 0)
    height_css = float(spec.get("h") or 0)
    if width_css <= 0 or height_css <= 0:
        raise ValueError("viewport size unavailable")
    image = Image.open(io.BytesIO(png)).convert("RGB")
    sx = image.width / width_css
    sy = image.height / height_css
    draw = ImageDraw.Draw(image)
    pad = 2
    for left, top, width, height in spec.get("rects") or []:
        draw.rectangle(
            [int(left * sx) - pad, int(top * sy) - pad,
             int((left + width) * sx) + pad, int((top + height) * sy) + pad],
            fill=(0, 0, 0),
        )
    out = io.BytesIO()
    image.save(out, format="PNG")
    return out.getvalue()


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _write_atomic(path: Path, data: bytes) -> str:
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
        return "saved"
    except Exception as exc:
        try:
            tmp.unlink()
        except Exception:
            pass
        return f"write failed: {type(exc).__name__}"


def _create_incident_dir(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    for attempt in range(40):
        suffix = secrets.token_hex(2 if attempt < 10 else 4)
        folder = root / f"{stamp}_{suffix}"
        try:
            folder.mkdir()  # exclusive: raises FileExistsError on a clash
            return folder
        except FileExistsError:
            continue
    raise FileExistsError("could not allocate a unique failure folder")


def _locate_source(exc: BaseException | None, project_root: str) -> dict:
    """Last project-owned frame of the exception, else the first non-checker caller."""
    frames: list[traceback.FrameSummary] = []
    if exc is not None and getattr(exc, "__traceback__", None) is not None:
        frames = traceback.extract_tb(exc.__traceback__)
    root = os.path.abspath(project_root)

    def owned(frame):
        try:
            return os.path.commonpath([os.path.abspath(frame.filename), root]) == root \
                and ".venv" not in frame.filename.replace("\\", "/").split("/")
        except Exception:
            return False

    chosen = None
    for frame in reversed(frames):
        if owned(frame):
            chosen = frame
            break
    if chosen is None and frames:
        chosen = frames[-1]
    origin = "exception traceback"
    if chosen is None:
        here = os.path.dirname(os.path.abspath(__file__))
        for frame in reversed(traceback.extract_stack()):
            if not os.path.abspath(frame.filename).startswith(here) and owned(frame):
                chosen = frame
                origin = "caller (no traceback)"
                break
    if chosen is None:
        return {"file": "unavailable", "function": "unavailable", "line": "unavailable", "origin": "none"}
    return {
        "file": relative_source_path(chosen.filename, project_root),
        "function": chosen.name,
        "line": chosen.lineno if chosen.lineno else "unavailable",
        "origin": origin,
    }


def _exception_chain(exc: BaseException | None) -> list[str]:
    chain, seen = [], set()
    while exc is not None and id(exc) not in seen and len(chain) < 4:
        seen.add(id(exc))
        chain.append(type(exc).__name__)
        exc = exc.__cause__ or exc.__context__ or getattr(exc, "cause", None)
    return chain


def _claim_incident(driver, exc) -> str | None:
    """Atomically mark this driver/exception as captured. Returns the prior marker or None."""
    with _claim_lock:
        for target in (driver, exc):
            if target is None:
                continue
            prior = _read_mark(target)
            if prior:
                return prior
        marker = "pending"
        for target in (driver, exc):
            if target is not None:
                _write_mark(target, marker)
        return None


def _read_mark(target) -> str | None:
    try:
        mark = vars(target).get(_DEDUPE_ATTR)
        if mark:
            return mark
    except TypeError:
        pass
    try:
        return _fallback_marks.get(target)
    except TypeError:
        return None


def _write_mark(target, marker: str) -> None:
    try:
        vars(target)[_DEDUPE_ATTR] = marker
        return
    except TypeError:
        pass
    try:
        _fallback_marks[target] = marker
    except TypeError:
        pass  # not markable: duplicate prevention is best effort for this object


def _update_marks(driver, exc, marker: str) -> None:
    with _claim_lock:
        for target in (driver, exc):
            if target is not None:
                _write_mark(target, marker)


# ---------------------------------------------------------------------------
# the checker
# ---------------------------------------------------------------------------
class FailedChecker:
    def __init__(self, root: str | os.PathLike | None = None,
                 timeouts: dict | None = None,
                 project_root: str | os.PathLike | None = None):
        self.root = Path(root) if root is not None else Path(get_runtime_dir()) / FAILED_DIR_NAME
        self.timeouts = {**DEFAULT_TIMEOUTS, **(timeouts or {})}
        self.project_root = str(project_root if project_root is not None else get_base_dir())

    # -- public ------------------------------------------------------------
    def capture(self, driver, *, stage: str = "", operation: str = "",
                exception: BaseException | None = None, worker_id=None,
                locator_key: str = "", selectors: Iterable[tuple[str, str]] | None = None,
                classification: str = "", restricted: bool = False) -> CaptureResult:
        """Collect evidence for one failure. Never raises.

        ``restricted=True`` is for provider verification / sending-restriction
        screens: only the sanitized condition and classification are recorded —
        no URL, title, screenshot, DOM or element probes.
        """
        try:
            return self._capture(driver, stage, operation, exception, worker_id,
                                 locator_key, selectors, classification, restricted)
        except Exception:  # last line of defence
            log.exception("Failed Checker internal error (ignored)")
            return CaptureResult(skipped="internal error")

    # -- internals ---------------------------------------------------------
    def _capture(self, driver, stage, operation, exception, worker_id,
                 locator_key, selectors, classification, restricted=False) -> CaptureResult:
        if os.environ.get(DISABLE_ENV, "").strip().lower() in ("1", "true", "yes"):
            return CaptureResult(skipped="disabled by environment")

        prior = _claim_incident(driver, exception)
        if prior:
            return CaptureResult(duplicate=True,
                                 folder=None if prior in ("pending", "failed") else Path(prior),
                                 skipped="duplicate incident")

        try:
            folder = _create_incident_dir(self.root)
        except Exception as exc:
            _update_marks(driver, exception, "failed")
            log.warning("Failed Checker could not create its folder: %s", type(exc).__name__)
            return CaptureResult(skipped=f"folder creation failed: {type(exc).__name__}")
        _update_marks(driver, exception, str(folder))

        result = CaptureResult(folder=folder)
        timestamp = datetime.now().astimezone().isoformat(timespec="seconds")

        # 1. URL + title ----------------------------------------------------
        url, title, url_status = "unavailable", "unavailable", "skipped: no driver"
        if restricted:
            url = title = "withheld (provider restriction/verification screen)"
            url_status = "withheld: provider restriction/verification screen"
        elif driver is not None:
            ok, value = _bounded(lambda: driver.current_url, self.timeouts["url"])
            url = sanitize_url(value) if ok else "unavailable"
            url_status = "ok" if ok else value
            ok_t, value_t = _bounded(lambda: driver.title, self.timeouts["url"])
            title = sanitize_text(value_t, 200) if ok_t else "unavailable"
            if not ok_t and url_status == "ok":
                url_status = f"title: {value_t}"

        # 2. screenshot / 3. HTML + element evidence ------------------------
        if restricted:
            result.screenshot = "omitted: provider restriction/verification screen"
            result.metadata, meta_detail = self._collect_metadata(
                None, folder, stage, operation, "", None, url, title, restricted=True)
        else:
            result.screenshot = self._collect_screenshot(driver, folder)
            result.metadata, meta_detail = self._collect_metadata(
                driver, folder, stage, operation, locator_key, selectors, url, title)

        # 4. link.txt (written last so it can report the other statuses) ----
        source = _locate_source(exception, self.project_root)
        lines = [
            ("timestamp", timestamp),
            ("page_url", url),
            ("page_title", title),
            ("automation_stage", sanitize_text(stage, 120) or "unspecified"),
            ("failed_operation", sanitize_text(operation, 120) or "unspecified"),
            ("failure_classification", sanitize_text(classification or (type(exception).__name__ if exception else ""), 120) or "unspecified"),
            ("exception_type", type(exception).__name__ if exception is not None else "none"),
            ("exception_chain", " <- ".join(_exception_chain(exception)) or "none"),
            ("exception_description", sanitize_exception_message(exception) or "none"),
            ("source_file", source["file"]),
            ("function", source["function"]),
            ("line", source["line"]),
            ("source_origin", source["origin"]),
            ("worker_id", sanitize_text(worker_id, 60) if worker_id is not None else "unspecified"),
            ("thread", sanitize_text(threading.current_thread().name, 60)),
            ("locator_key", sanitize_text(locator_key, 80) or "none"),
            ("url_status", url_status),
            ("screenshot_status", result.screenshot),
            ("metadata_status", result.metadata),
        ]
        text = "".join(f"{key}: {value}\n" for key, value in lines)
        result.link = _write_atomic(folder / "link.txt", text.encode("utf-8", "replace"))
        result.details = meta_detail
        return result

    def _collect_screenshot(self, driver, folder: Path) -> str:
        if driver is None:
            return "omitted: no driver"
        ok, spec = _bounded(lambda: driver.execute_script(browser_probes.SENSITIVE_RECTS_JS),
                            self.timeouts["probe"])
        if not ok:
            return f"omitted: redaction map unavailable ({spec})"
        if not isinstance(spec, dict) or not spec.get("w"):
            return "omitted: redaction map unavailable (unexpected result)"
        ok, png = _bounded(driver.get_screenshot_as_png, self.timeouts["screenshot"])
        if not ok:
            return f"omitted: capture failed ({png})"
        if not isinstance(png, (bytes, bytearray)):
            return "omitted: capture failed (no image data)"
        try:
            redacted = _redact_png(bytes(png), spec)
        except Exception as exc:
            return f"omitted: safe redaction not possible ({type(exc).__name__})"
        status = _write_atomic(folder / "screenshot.png", redacted)
        if status != "saved":
            return status
        extra = f"; {len(spec.get('rects') or [])} region(s) redacted"
        if spec.get("truncated"):
            extra += " (region limit reached)"
        return "saved" + extra

    def _collect_metadata(self, driver, folder, stage, operation, locator_key,
                          selectors, url, title, restricted=False) -> tuple[str, dict]:
        sections: list[tuple[str, object]] = [
            ("Context", {
                "page_url": url, "page_title": title,
                "stage": sanitize_text(stage, 120) or "unspecified",
                "failed_operation": sanitize_text(operation, 120) or "unspecified",
                "locator_key": sanitize_text(locator_key, 80) or "none",
            })
        ]
        statuses: dict[str, str] = {}
        skeleton: str | None = None

        if restricted:
            note = "withheld: provider restriction/verification screen (classification only)"
            statuses["page_source"] = statuses["frame_context"] = statuses["element_probes"] = note
        elif driver is None:
            statuses["page_source"] = statuses["frame_context"] = statuses["element_probes"] = "skipped: no driver"
        else:
            ok, source = _bounded(lambda: driver.page_source, self.timeouts["source"])
            if ok:
                skeleton, stats = sanitize_page_source(source)
                statuses["page_source"] = "ok" if "error" not in stats else f"sanitizer error: {stats['error']}"
                sections.append(("Skeleton statistics", stats))
            else:
                statuses["page_source"] = str(source)

            ok, frame = _bounded(lambda: driver.execute_script(browser_probes.FRAME_CONTEXT_JS),
                                 self.timeouts["probe"])
            if ok and isinstance(frame, dict):
                statuses["frame_context"] = "ok"
                sections.append(("Frame / dialog context", _clean_json(frame)))
            else:
                statuses["frame_context"] = str(frame) if not ok else "unexpected result"

            probes, probe_status = self._probe_selectors(driver, selectors)
            statuses["element_probes"] = probe_status
            sections.append(("Failed locator / element probes", probes))

        sections.insert(1, ("Collection status", statuses))
        report = render_report(sections, skeleton)
        status = _write_atomic(folder / "metadata.html", report.encode("utf-8", "replace"))
        return status, statuses

    def _probe_selectors(self, driver, selectors) -> tuple[list, str]:
        chosen = [s for s in list(selectors or [])[:MAX_SELECTORS] if isinstance(s, (tuple, list)) and len(s) == 2]
        if not chosen:
            return [], "no locator supplied by caller"
        results, problems = [], 0
        for by, value in chosen:
            entry: dict = {"by": sanitize_text(by, 30), "selector": sanitize_text(value, 300), "matches": []}
            ok, found = _bounded(lambda b=by, v=value: driver.find_elements(b, v), self.timeouts["probe"])
            if not ok:
                entry["error"] = str(found)
                problems += 1
                results.append(entry)
                continue
            entry["match_count"] = len(found)
            for element in list(found)[:MAX_MATCHES_PER_SELECTOR]:
                ok, info = _bounded(
                    lambda el=element: driver.execute_script(browser_probes.PROBE_ELEMENT_JS, el),
                    self.timeouts["probe"])
                if ok and isinstance(info, dict):
                    entry["matches"].append(_clean_json(info))
                else:
                    entry["matches"].append({"error": str(info)})
                    problems += 1
            results.append(entry)
        return results, "ok" if not problems else f"partial ({problems} probe problem(s))"


def _clean_json(value, depth: int = 0):
    """Defensive sanitize of probe output before it is rendered."""
    if depth > 6:
        return REDACTED
    if isinstance(value, dict):
        return {sanitize_text(k, 60): _clean_json(v, depth + 1) for k, v in list(value.items())[:60]}
    if isinstance(value, (list, tuple)):
        return [_clean_json(v, depth + 1) for v in list(value)[:40]]
    if isinstance(value, str):
        return sanitize_free_text_with_urls(value, 300)
    if isinstance(value, (bool, int, float)) or value is None:
        return value
    return sanitize_text(value, 100)


# ---------------------------------------------------------------------------
# module-level convenience used by integrations
# ---------------------------------------------------------------------------
_default: FailedChecker | None = None
_default_lock = threading.Lock()


def get_failed_checker() -> FailedChecker:
    global _default
    with _default_lock:
        if _default is None:
            _default = FailedChecker()
        return _default


def capture_failure(driver, *, stage: str = "", operation: str = "",
                    exception: BaseException | None = None, worker_id=None,
                    locator_key: str = "", selectors: Sequence[tuple[str, str]] | None = None,
                    classification: str = "", restricted: bool = False) -> CaptureResult:
    """Capture evidence for an unresolved failure. Safe to call from any cleanup path.

    Call this ONLY when a browser is about to close because of an unresolved
    failure — never on normal shutdown or after a successful recovery.
    """
    try:
        return get_failed_checker().capture(
            driver, stage=stage, operation=operation, exception=exception,
            worker_id=worker_id, locator_key=locator_key, selectors=selectors,
            classification=classification, restricted=restricted)
    except Exception:
        return CaptureResult(skipped="internal error")
