"""Failed Checker against a real Firefox and synthetic HTML only.

Opt in with OUTLOOK_UI_BROWSER_TESTS=1. No Outlook, no network, no credentials.
"""

import os
from pathlib import Path
from urllib.parse import quote

import pytest
from PIL import Image
from selenium import webdriver
from selenium.webdriver.firefox.options import Options
from selenium.webdriver.firefox.service import Service

from mail_engine.failed_checker import FailedChecker

pytestmark = pytest.mark.skipif(os.getenv("OUTLOOK_UI_BROWSER_TESTS") != "1", reason="opt-in offline Firefox tests")

PAGE = """<!doctype html><html><head><title>Synthetic</title>
<style>body{margin:0;background:#fff;font:16px sans-serif}
#editor{position:absolute;left:20px;top:100px;width:300px;height:60px;border:1px solid #888;background:#e8f0ff}
#promo{position:absolute;left:20px;top:200px;width:300px;height:80px;background:#ffe0a0}
#newMail{position:absolute;left:20px;top:20px;width:120px;height:40px}
#cover{position:absolute;left:10px;top:10px;width:200px;height:70px;background:rgba(255,0,0,.4)}</style></head>
<body>
 <button id="newMail" aria-label="New mail">New mail</button>
 <div id="cover" role="dialog" aria-modal="true" aria-label="Upgrade">Upgrade now</div>
 <div id="editor" role="textbox" contenteditable="true" aria-label="Message body">secret body to.person@example.org</div>
 <div id="promo">Contact: stray.address@example.org</div>
 <input id="subject" type="text" value="private subject" style="position:absolute;left:20px;top:300px">
</body></html>"""


@pytest.fixture(scope="module")
def browser():
    root = Path(__file__).resolve().parents[2]
    options = Options()
    options.add_argument("-headless")
    options.add_argument("--width=800")
    options.add_argument("--height=600")
    driver = webdriver.Firefox(service=Service(str(root / "drivers" / "geckodriver.exe")), options=options)
    yield driver
    driver.quit()


def test_real_browser_capture_is_redacted_and_read_only(browser, tmp_path):
    browser.get("data:text/html;charset=utf-8," + quote(PAGE))
    before = browser.page_source
    checker = FailedChecker(root=tmp_path / "Failed", project_root=Path(__file__).resolve().parents[2])

    result = checker.capture(browser, stage="compose", operation="click New mail",
                             locator_key="NEW_MAIL", selectors=[("css selector", "#newMail")])

    folder = result.folder
    assert {p.name for p in folder.iterdir()} == {"screenshot.png", "link.txt", "metadata.html"}
    assert browser.page_source == before                      # DOM untouched

    link = (folder / "link.txt").read_text(encoding="utf-8")
    assert "page_url: data:<redacted>" in link and "page_title: Synthetic" in link
    assert "screenshot_status: saved" in link

    html = (folder / "metadata.html").read_text(encoding="utf-8")
    for leaked in ("to.person@example.org", "stray.address@example.org", "secret body", "private subject"):
        assert leaked not in html and leaked not in link
    assert "match_count" in html and "newMail" in html
    assert "Upgrade now" in html                             # dialog text is evidence and is kept
    # The failed element is obstructed by #cover: the probe must say so.
    assert "cover" in html and "topmost_at_center" in html

    image = Image.open(folder / "screenshot.png").convert("RGB")
    scale = image.width / browser.execute_script("return window.innerWidth")
    editor = (int(100 * scale), int(130 * scale))             # inside #editor
    promo_text = (int(30 * scale), int(212 * scale))          # row with the stray address
    subject = (int(60 * scale), int(310 * scale))             # inside the subject input
    assert image.getpixel(editor) == (0, 0, 0)
    assert image.getpixel(subject) == (0, 0, 0)
    dark = sum(1 for dx in range(0, int(120 * scale), 3)
               if image.getpixel((promo_text[0] + dx, promo_text[1])) == (0, 0, 0))
    assert dark > 5                                           # the email text run was masked
    assert image.getpixel((int(700 * scale), int(500 * scale))) == (255, 255, 255)


# ---------------------------------------------------------------------------
# Production hook (MailSender._capture_failed_checker) against a real browser
# ---------------------------------------------------------------------------
HOOK_PAGE = """<!doctype html><html><head><title>Compose (synthetic)</title></head><body>
<div id="adPanel" role="dialog" aria-label="Promotion" style="position:fixed;left:0;top:0;width:100%;height:100%;
     background:rgba(0,0,0,.2)">Try Copilot - promo for someone@example.org</div>
<input type="text" aria-label="Add a subject" value="confidential subject" style="margin:120px">
</body></html>"""


def test_production_hook_probes_real_locators_on_obstructed_element(browser, failed_dir):
    from mail_engine.automation.sender_worker import MailSender
    from mail_engine.locators import Locators

    from mail_engine.failed_checker import checker as checker_mod
    # The module-scoped driver was already captured by the previous test; production
    # gets a fresh browser per incident, so clear the once-per-driver marker here.
    vars(browser).pop(checker_mod._DEDUPE_ATTR, None)
    browser.get("data:text/html;charset=utf-8," + quote(HOOK_PAGE))
    before = browser.page_source
    sender = MailSender.__new__(MailSender)
    sender.driver, sender.loc, sender.sender_row = browser, Locators(), 11
    sender._last_unfound_locator = "SUBJECT_FIELD"          # what _js_fallback_find records

    sender._capture_failed_checker("three consecutive send failures",
                                   exception=LookupError("Subject field missing"),
                                   classification="CONSECUTIVE_SEND_FAILURES")

    (folder,) = [p for p in failed_dir.iterdir() if p.is_dir()]
    assert {p.name for p in folder.iterdir()} == {"screenshot.png", "link.txt", "metadata.html"}
    link = (folder / "link.txt").read_text(encoding="utf-8")
    html = (folder / "metadata.html").read_text(encoding="utf-8")
    assert "locator_key: SUBJECT_FIELD" in link and "worker_id: row-11" in link
    assert "source_file:" in link and "function:" in link
    assert "match_count" in html and "Add a subject" in html     # the real locator matched the element
    assert "adPanel" in html                                     # ...and the obstructing overlay is named
    for leaked in ("someone@example.org", "confidential subject"):
        assert leaked not in html and leaked not in link
    assert browser.page_source == before
