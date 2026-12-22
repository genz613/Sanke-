"""Failed Checker — offline tests (synthetic HTML, fake drivers, temp directories).

No Outlook, no network, no real credentials or recipients. Run:
    .venv/Scripts/python.exe -m pytest tests/unit/test_failed_checker.py -q
"""

from __future__ import annotations

import io
import threading
import time
from pathlib import Path

import pytest
from PIL import Image

from mail_engine.failed_checker import FailedChecker, capture_failure
from mail_engine.failed_checker import browser_probes, checker as checker_mod
from mail_engine.failed_checker.html_sanitizer import sanitize_page_source
from mail_engine.failed_checker.sanitize import (
    sanitize_exception_message,
    sanitize_text,
    sanitize_url,
)

SECRET_EMAIL = "victim.person@example-corp.com"
SECRET_PASSWORD = "Hunter2-Password!"
SECRET_TOKEN = "fixture-token-00000000000000000000"


def make_png(width=200, height=100, color=(255, 255, 255)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buffer, format="PNG")
    return buffer.getvalue()


SYNTHETIC_PAGE = f"""<!doctype html><html><head><title>t</title>
<script>var secret = "{SECRET_TOKEN}";</script><style>.x{{color:red}}</style></head>
<body>
 <nav id="nav" class="left-rail" role="navigation" aria-label="Folders">
   <button id="newMail" class="primary btn" aria-label="New mail" title="New mail">New mail</button>
 </nav>
 <div id="promo" class="promo-panel" role="dialog" aria-modal="true">Try Copilot today
   <button class="close" aria-label="Dismiss">Close</button></div>
 <div id="meControl" aria-label="Account manager for Victim Person">VP</div>
 <div id="toWell" aria-label="To"><span>{SECRET_EMAIL}</span></div>
 <div id="editor" role="textbox" contenteditable="true" aria-label="Message body">
   Dear {SECRET_EMAIL}, your code is 123456</div>
 <input id="subject" type="text" value="Quarterly numbers" aria-label="Add a subject">
 <input id="pw" type="password" name="passwd" value="{SECRET_PASSWORD}">
 <input type="hidden" name="csrf" value="{SECRET_TOKEN}">
 <a id="lnk" href="https://x.example/path?token={SECRET_TOKEN}">Help</a>
 <img src="https://tracker.example/pixel.gif?u={SECRET_EMAIL}" alt="logo">
 <iframe id="ads" src="https://ads.example/frame?c={SECRET_TOKEN}" title="Advertisement"></iframe>
 <div role="listbox"><div role="option" id="AAMkADQxYzY3ZTAtMTIzNDU2Nzg5MA1234567890abcdef">
   Subject line for {SECRET_EMAIL}</div></div>
</body></html>"""


class FakeDriver:
    """Minimal Selenium-driver stand-in. Scripts are matched by their constant."""

    def __init__(self, *, url="https://outlook.live.com/mail/0/inbox", title="Inbox - Outlook",
                 source=SYNTHETIC_PAGE, rects=None, png=None, dead=False, fail=(), delay=None):
        self._url, self._title, self._source = url, title, source
        self._rects = rects if rects is not None else []
        self._png = png if png is not None else make_png()
        self._dead = dead
        self._fail = set(fail)
        self._delay = delay or {}
        self.mutations = []          # anything that would modify the page
        self.quit_called = False

    def _guard(self, name):
        if self._dead:
            raise ConnectionError(f"Browser disconnected for {SECRET_EMAIL}")
        if name in self._fail:
            raise RuntimeError(f"{name} failed")
        if name in self._delay:
            time.sleep(self._delay[name])

    @property
    def current_url(self):
        self._guard("url")
        return self._url

    @property
    def title(self):
        self._guard("title")
        return self._title

    @property
    def page_source(self):
        self._guard("source")
        return self._source

    def get_screenshot_as_png(self):
        self._guard("screenshot")
        return self._png

    def execute_script(self, script, *args):
        if script is browser_probes.SENSITIVE_RECTS_JS:
            self._guard("rects")
            return {"w": 200, "h": 100, "rects": self._rects, "truncated": False}
        if script is browser_probes.FRAME_CONTEXT_JS:
            self._guard("frame")
            return {"in_frame": False, "frame_count": 1, "dialogs": [{"tag": "div", "id": "promo",
                    "text": f"Try Copilot today {SECRET_EMAIL}"}]}
        if script is browser_probes.PROBE_ELEMENT_JS:
            self._guard("probe")
            return {"tag": "button", "id": "newMail", "cls": "primary btn", "rendered": False,
                    "topmost_at_center": {"tag": "div", "id": "promo"}}
        self.mutations.append(script)
        raise AssertionError("unexpected script")

    def find_elements(self, by, value):
        self._guard("find")
        return [object()]

    def quit(self):
        self.quit_called = True

    # anything that mutates the page must never be called
    def get(self, *a, **k): self.mutations.append("get"); raise AssertionError
    def refresh(self, *a, **k): self.mutations.append("refresh"); raise AssertionError
    def switch_to(self): self.mutations.append("switch_to"); raise AssertionError


def failures(root: Path):
    return sorted(p for p in root.iterdir() if p.is_dir()) if root.exists() else []


def read(folder: Path, name: str) -> str:
    return (folder / name).read_text(encoding="utf-8")


@pytest.fixture
def fc(tmp_path):
    return FailedChecker(root=tmp_path / "Failed", project_root=Path(__file__).resolve().parents[2])


def boom():
    raise LookupError(f"Message: no such element for {SECRET_EMAIL} password={SECRET_PASSWORD}\n"
                      f"Stacktrace:\n  at secret_internal_frame")


# ---------------------------------------------------------------------------
# folder layout, link.txt, source location
# ---------------------------------------------------------------------------
def test_creates_unique_folder_with_three_files(fc, tmp_path):
    driver = FakeDriver(rects=[[10, 10, 50, 20]])
    try:
        boom()
    except LookupError as exc:
        result = fc.capture(driver, stage="compose", operation="find BCC field", exception=exc,
                            worker_id="W3", locator_key="BCC_FIELD",
                            selectors=[("css selector", "#bcc")])
    folder = result.folder
    assert folder.parent == tmp_path / "Failed"
    assert {p.name for p in folder.iterdir()} == {"screenshot.png", "link.txt", "metadata.html"}
    assert not list(folder.glob("*.tmp"))
    import re
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}_[0-9a-f]{4}", folder.name)

    link = read(folder, "link.txt")
    for expected in ("page_url: https://outlook.live.com/mail/0/inbox", "page_title: Inbox - Outlook",
                     "automation_stage: compose", "failed_operation: find BCC field",
                     "exception_type: LookupError", "source_file: tests/unit/test_failed_checker.py",
                     "function: boom", "worker_id: W3", "locator_key: BCC_FIELD",
                     "screenshot_status: saved", "metadata_status: saved"):
        assert expected in link, expected
    assert "line: " in link and "line: unavailable" not in link


def test_never_mutates_browser(fc):
    driver = FakeDriver()
    fc.capture(driver, stage="s", operation="o", selectors=[("xpath", "//button")])
    assert driver.mutations == [] and driver.quit_called is False


def test_source_path_has_no_absolute_or_user_path(fc):
    try:
        boom()
    except LookupError as exc:
        folder = fc.capture(FakeDriver(), exception=exc).folder
    link = read(folder, "link.txt")
    assert "Users" not in link and ":\\" not in link and "C:/" not in link


# ---------------------------------------------------------------------------
# privacy
# ---------------------------------------------------------------------------
def test_url_sanitization():
    cleaned = sanitize_url(
        f"https://user:pw@login.live.com:443/oauth20_authorize.srf/{SECRET_TOKEN}/x@y.com?"
        f"client_id=abc&code={SECRET_TOKEN}&login_hint={SECRET_EMAIL}#access_token={SECRET_TOKEN}")
    assert "user:pw" not in cleaned and SECRET_TOKEN not in cleaned and SECRET_EMAIL not in cleaned
    assert "x@y.com" not in cleaned and "access_token" not in cleaned
    assert cleaned.startswith("https://login.live.com:443/oauth20_authorize.srf/")
    assert "code=<redacted>" in cleaned and "login_hint=<redacted>" in cleaned
    assert sanitize_url("data:text/html,<b>" + SECRET_EMAIL) == "data:<redacted>"


def test_exception_description_is_sanitized(fc):
    try:
        boom()
    except LookupError as exc:
        text = sanitize_exception_message(exc)
        folder = fc.capture(FakeDriver(), exception=exc).folder
    assert SECRET_EMAIL not in text and SECRET_PASSWORD not in text and "secret_internal_frame" not in text
    link = read(folder, "link.txt")
    assert SECRET_EMAIL not in link and SECRET_PASSWORD not in link and "secret_internal_frame" not in link
    assert "<redacted>" in link


def test_html_skeleton_keeps_structure_and_drops_secrets():
    skeleton, stats = sanitize_page_source(SYNTHETIC_PAGE)
    # structure preserved
    for kept in ('id="newMail"', 'class="primary btn"', 'role="dialog"', 'aria-label="New mail"',
                 'aria-label="Dismiss"', "<button", ">New mail<", "Try Copilot today", 'id="ads"'):
        assert kept in skeleton, kept
    # secrets / executable / external content gone
    for banned in (SECRET_EMAIL, SECRET_PASSWORD, SECRET_TOKEN, "<script", "<style", "href=", "src=",
                   "tracker.example", "ads.example", "Quarterly numbers", "your code is 123456",
                   "Victim Person", "name=\"csrf\"", "value="):
        assert banned not in skeleton, banned
    assert stats["redacted_regions"] >= 4 and "[redacted text]" in skeleton


def test_metadata_html_is_inert_and_clean(fc):
    driver = FakeDriver()
    folder = fc.capture(driver, stage="compose", operation="click send",
                        locator_key="SEND_BUTTON", selectors=[("xpath", "//button[@id='newMail']")]).folder
    html = read(folder, "metadata.html")
    assert "<script" not in html.lower().replace("&lt;script", "")
    assert "Content-Security-Policy" in html and "default-src 'none'" in html
    for banned in (SECRET_EMAIL, SECRET_PASSWORD, SECRET_TOKEN):
        assert banned not in html
    assert "SEND_BUTTON" in html and "//button[@id=&#x27;newMail&#x27;]" in html
    assert "match_count" in html and "topmost_at_center" in html and "newMail" in html
    assert "Frame / dialog context" in html


def test_no_invented_locator_info(fc):
    folder = fc.capture(FakeDriver(), stage="s", operation="o").folder
    assert "no locator supplied by caller" in read(folder, "metadata.html")


def test_screenshot_redaction_blacks_out_regions_only(fc):
    folder = fc.capture(FakeDriver(rects=[[20, 20, 60, 30]], png=make_png(200, 100))).folder
    image = Image.open(folder / "screenshot.png").convert("RGB")
    assert image.getpixel((40, 30)) == (0, 0, 0)          # inside the redacted rectangle
    assert image.getpixel((150, 80)) == (255, 255, 255)   # untouched elsewhere


def test_screenshot_redaction_scales_with_device_pixel_ratio(fc):
    # 2x HiDPI: image is 400x200 for a 200x100 CSS viewport.
    folder = fc.capture(FakeDriver(rects=[[20, 20, 60, 30]], png=make_png(400, 200))).folder
    image = Image.open(folder / "screenshot.png").convert("RGB")
    assert image.getpixel((80, 60)) == (0, 0, 0)
    assert image.getpixel((20, 20)) == (255, 255, 255)


def test_screenshot_omitted_when_redaction_map_unavailable(fc):
    folder = fc.capture(FakeDriver(fail=("rects",))).folder
    assert not (folder / "screenshot.png").exists()
    assert "screenshot_status: omitted: redaction map unavailable" in read(folder, "link.txt")


def test_screenshot_omitted_when_png_is_unusable(fc):
    folder = fc.capture(FakeDriver(png=b"not-a-png")).folder
    assert not (folder / "screenshot.png").exists()
    assert "safe redaction not possible" in read(folder, "link.txt")


# ---------------------------------------------------------------------------
# reliability
# ---------------------------------------------------------------------------
def test_partial_capture_when_screenshot_fails(fc):
    folder = fc.capture(FakeDriver(fail=("screenshot",)), stage="s").folder
    assert (folder / "link.txt").exists() and (folder / "metadata.html").exists()
    assert not (folder / "screenshot.png").exists()
    assert "screenshot_status: omitted: capture failed" in read(folder, "link.txt")


def test_partial_capture_when_html_fails(fc):
    folder = fc.capture(FakeDriver(fail=("source",))).folder
    assert (folder / "screenshot.png").exists()
    html = read(folder, "metadata.html")
    assert "<th>page_source</th><td>RuntimeError: source failed</td>" in html


def test_already_disconnected_browser(fc):
    try:
        boom()
    except LookupError as exc:
        result = fc.capture(FakeDriver(dead=True), stage="compose", operation="send", exception=exc)
    folder = result.folder
    link = read(folder, "link.txt")
    assert "page_url: unavailable" in link and "exception_type: LookupError" in link
    assert "function: boom" in link
    assert SECRET_EMAIL not in link and SECRET_EMAIL not in read(folder, "metadata.html")
    assert (folder / "metadata.html").exists() and not (folder / "screenshot.png").exists()


def test_no_driver_at_all(fc):
    result = fc.capture(None, stage="launch", operation="launch_browser", exception=RuntimeError("x"))
    assert "skipped: no driver" in read(result.folder, "link.txt") or "no driver" in read(result.folder, "link.txt")
    assert result.link == "saved"


def test_timeouts_bound_collection(tmp_path):
    fc = FailedChecker(root=tmp_path / "Failed", timeouts={"url": 0.2, "screenshot": 0.2,
                                                           "source": 0.2, "probe": 0.2})
    driver = FakeDriver(delay={"url": 3, "title": 3, "screenshot": 3, "source": 3, "frame": 3, "rects": 3})
    started = time.monotonic()
    result = fc.capture(driver, stage="s")
    assert time.monotonic() - started < 2.5
    assert "timed out" in read(result.folder, "link.txt")
    assert (result.folder / "link.txt").exists() and (result.folder / "metadata.html").exists()


def test_unwritable_root_never_raises(tmp_path):
    blocker = tmp_path / "Failed"
    blocker.write_text("i am a file, not a directory")
    result = FailedChecker(root=blocker).capture(FakeDriver(), stage="s")
    assert result.folder is None and "folder creation failed" in result.skipped


def test_single_file_write_failure_is_isolated(fc, monkeypatch):
    real = checker_mod._write_atomic

    def flaky(path, data):
        if path.name == "screenshot.png":
            return "write failed: OSError"
        return real(path, data)

    monkeypatch.setattr(checker_mod, "_write_atomic", flaky)
    folder = fc.capture(FakeDriver(rects=[[0, 0, 5, 5]])).folder
    assert "screenshot_status: write failed: OSError" in read(folder, "link.txt")
    assert (folder / "metadata.html").exists()


def test_internal_error_is_swallowed(fc, monkeypatch):
    monkeypatch.setattr(fc, "_capture", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("bug")))
    assert fc.capture(FakeDriver()).skipped == "internal error"


def test_module_function_never_raises(monkeypatch):
    monkeypatch.setattr(checker_mod, "get_failed_checker", lambda: (_ for _ in ()).throw(RuntimeError("x")))
    assert capture_failure(FakeDriver(), stage="s").skipped == "internal error"


def test_env_kill_switch(fc, monkeypatch):
    monkeypatch.setenv("FAILED_CHECKER_DISABLED", "1")
    result = fc.capture(FakeDriver())
    assert result.folder is None and not fc.root.exists()


# ---------------------------------------------------------------------------
# concurrency and duplicate prevention
# ---------------------------------------------------------------------------
def test_concurrent_workers_get_separate_folders(fc):
    drivers = [FakeDriver(rects=[[1, 1, 10, 10]]) for _ in range(24)]
    results = [None] * len(drivers)

    def work(i):
        results[i] = fc.capture(drivers[i], stage="s", worker_id=i)

    threads = [threading.Thread(target=work, args=(i,)) for i in range(len(drivers))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    folders = {r.folder for r in results}
    assert len(folders) == len(drivers) and len(failures(fc.root)) == len(drivers)
    for r in results:
        assert {p.name for p in r.folder.iterdir()} == {"screenshot.png", "link.txt", "metadata.html"}
    for i, r in enumerate(results):  # no cross-contamination of worker ids
        assert f"worker_id: {i}\n" in read(r.folder, "link.txt")


def test_same_driver_is_captured_once_even_concurrently(fc):
    driver = FakeDriver()
    results = []

    def work():
        results.append(fc.capture(driver, stage="s"))

    threads = [threading.Thread(target=work) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(failures(fc.root)) == 1
    assert sum(1 for r in results if not r.duplicate) == 1


def test_same_exception_without_driver_is_captured_once(fc):
    exc = RuntimeError("launch failed")
    assert not fc.capture(None, exception=exc).duplicate
    assert fc.capture(None, exception=exc).duplicate
    assert len(failures(fc.root)) == 1


def test_folder_name_collision_is_retried(fc, monkeypatch):
    values = iter(["aaaa", "aaaa", "bbbb"])
    monkeypatch.setattr(checker_mod.secrets, "token_hex", lambda n: next(values))
    monkeypatch.setattr(checker_mod, "datetime", type("D", (), {
        "now": staticmethod(lambda tz=None: __import__("datetime").datetime(2026, 12, 6, 16, 30, 21)),
    }))
    first = fc.capture(FakeDriver())
    second = fc.capture(FakeDriver())
    assert first.folder.name.endswith("_aaaa") and second.folder.name.endswith("_bbbb")


# ---------------------------------------------------------------------------
# no capture on normal shutdown; existing cleanup unchanged
# ---------------------------------------------------------------------------
def test_normal_browser_shutdown_creates_no_failure_folder(tmp_path, monkeypatch):
    from mail_engine.browser.browser_manager import BrowserManager

    monkeypatch.setattr(checker_mod, "_default", FailedChecker(root=tmp_path / "Failed"))
    manager = object.__new__(BrowserManager)
    manager.driver = FakeDriver()
    manager.profile_dir = None
    manager.close_browser()
    assert manager.driver.quit_called is True
    assert not (tmp_path / "Failed").exists()


def test_caller_cleanup_still_runs_when_checker_breaks(monkeypatch):
    """The integration pattern: capture, then the original cleanup, whatever happened."""
    monkeypatch.setattr(checker_mod, "get_failed_checker", lambda: (_ for _ in ()).throw(RuntimeError("x")))
    driver, order = FakeDriver(), []
    try:
        capture_failure(driver, stage="s", exception=RuntimeError("original"))
        order.append("capture-returned")
    finally:
        driver.quit()
        order.append("cleanup")
    assert order == ["capture-returned", "cleanup"] and driver.quit_called


def test_capture_does_not_alter_original_exception(fc):
    exc = LookupError("original")
    tb = exc.__traceback__
    fc.capture(FakeDriver(), exception=exc)
    assert str(exc) == "original" and exc.__traceback__ is tb and type(exc) is LookupError


def test_sanitize_text_handles_garbage():
    assert sanitize_text(None) == "" and sanitize_text(object()) != ""
    assert SECRET_EMAIL not in sanitize_text(f"mail {SECRET_EMAIL} phone +1 (555) 123-4567")
