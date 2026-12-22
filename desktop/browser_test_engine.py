"""Test-mode run in a real Firefox window: no network, no account, no mail.

Started by ``Automation.exe --browser-test`` (Test mode only). The engine's own
BrowserManager opens Firefox on a local synthetic compose page; every "batch" fills
Subject and Body, reads them back and presses a local "Save draft" button. The same
pause/stop checkpoint as the real engine sits before each batch, and each batch takes
a few seconds, so Start / Pause / Resume / Stop can be tried by hand.
"""

import tempfile
import time
from pathlib import Path

from mail_engine.automation.run_control import control as _control

PAGE = """<!doctype html><meta charset="utf-8"><title>Synthetic compose (test mode)</title>
<body style="font-family:sans-serif;margin:24px">
<h2>Synthetic compose - test mode, nothing is sent</h2>
<input aria-label="Subject" style="width:480px"><br><br>
<div contenteditable="true" role="textbox" aria-label="Message body"
     style="width:480px;height:120px;border:1px solid #888"></div><br>
<button id="save" onclick="document.getElementById('status').textContent =
  'Draft saved: ' + document.querySelector('[aria-label=Subject]').value">Save draft</button>
<p id="status"></p>"""


def make_browser_test_runner(accounts=3, batches=4, seconds_per_batch=2.5, control=_control, browser_factory=None):
    def run(retry_verified=False):
        from selenium.webdriver.common.by import By
        from mail_engine.browser.browser_manager import BrowserManager

        print("[TEST MODE] Browser test: a real Firefox window on a local synthetic page; nothing is sent.")
        page = Path(tempfile.mkdtemp(prefix="automation_browser_test_")) / "compose.html"
        page.write_text(PAGE, encoding="utf-8")
        bm = (browser_factory or (lambda: BrowserManager(headless=False, incognito=False)))()
        driver = bm.launch_browser()
        if driver is None:
            raise RuntimeError("Firefox could not be started (see the log above).")
        print(f"[TEST MODE] Firefox {driver.capabilities.get('browserVersion', '?')} started.")
        done = 0
        try:
            driver.get(page.as_uri())
            for a in range(1, accounts + 1):
                if not control.checkpoint(poll=0.1):
                    print(f"[TEST MODE] Stop requested; {done} batch(es) done, no new account started.")
                    return
                print(f"[TEST MODE] account sim{a}@example.test: page ready (synthetic sign-in)")
                for b in range(1, batches + 1):
                    if not control.checkpoint(poll=0.1):
                        print(f"[TEST MODE] Stop requested at a safe point; {done} batch(es) done.")
                        return
                    subject = f"Synthetic subject sim{a} batch {b}"
                    try:
                        field = driver.find_element(By.CSS_SELECTOR, "[aria-label=Subject]")
                        body = driver.find_element(By.CSS_SELECTOR, "[aria-label='Message body']")
                        field.clear()
                        field.send_keys(subject)
                        driver.execute_script("arguments[0].textContent = ''", body)
                        body.send_keys(f"Synthetic body for batch {b}. Not sent.")
                        driver.find_element(By.ID, "save").click()
                        saved = driver.find_element(By.ID, "status").text
                    except Exception as exc:
                        raise RuntimeError(f"The test browser stopped responding ({type(exc).__name__}); "
                                           f"{done} batch(es) were done.") from None
                    if saved != f"Draft saved: {subject}":
                        raise RuntimeError(f"Field check failed in batch {b}: the page showed {saved!r}.")
                    done += 1
                    print(f"[TEST MODE] sim{a}@example.test batch {b}/{batches}: fields filled and checked, "
                          f"draft saved locally ({done} done)")
                    time.sleep(seconds_per_batch)
            print(f"[TEST MODE] Browser test complete: {done} batch(es), nothing sent.")
        finally:
            bm.close_browser()
            print("[TEST MODE] Firefox closed.")
    return run
