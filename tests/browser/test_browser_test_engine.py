"""Automation.exe --browser-test runner in a real (headless) Firefox. Opt in with OUTLOOK_UI_BROWSER_TESTS=1.
Local synthetic page only: no network, no account, no mail."""

import os
import threading
import time

import pytest

from desktop.browser_test_engine import make_browser_test_runner
from mail_engine.automation.run_control import RunControl
from mail_engine.browser.browser_manager import BrowserManager

pytestmark = pytest.mark.skipif(os.getenv("OUTLOOK_UI_BROWSER_TESTS") != "1", reason="opt-in offline Firefox tests")


def headless():
    return BrowserManager(headless=True, incognito=False)


def test_full_run_fills_every_batch_and_closes_firefox(capsys):
    make_browser_test_runner(accounts=2, batches=2, seconds_per_batch=0, control=RunControl(),
                             browser_factory=headless)()
    out = capsys.readouterr().out
    assert out.count("fields filled and checked") == 4
    assert "Browser test complete: 4 batch(es), nothing sent." in out and "Firefox closed." in out


def test_pause_holds_resume_continues_without_repeating_and_stop_ends_at_a_checkpoint(capsys):
    control = RunControl()
    run = make_browser_test_runner(accounts=1, batches=6, seconds_per_batch=0.6, control=control,
                                   browser_factory=headless)
    t = threading.Thread(target=run)
    t.start()
    deadline = time.monotonic() + 60
    while "batch 2/6" not in capsys.readouterr().out and time.monotonic() < deadline:
        time.sleep(0.2)            # (readouterr consumes; batch 2 marks a running browser)
    control.pause()
    time.sleep(2.5)
    held = capsys.readouterr().out
    assert held.count("fields filled and checked") <= 1      # at most the batch already under way
    control.resume()
    time.sleep(1.5)
    control.stop()
    t.join(30)
    out = held + capsys.readouterr().out
    assert not t.is_alive()
    assert "Stop requested at a safe point" in out and "Firefox closed." in out
    lines = [l for l in out.splitlines() if "fields filled and checked" in l]
    assert len(lines) == len(set(lines))                     # resume never repeats a batch


def test_closed_browser_is_reported_as_an_error_not_a_hang():
    class Closing:
        def __init__(self):
            self.bm = headless()
            self.profile_dir = None

        def launch_browser(self):
            d = self.bm.launch_browser()
            orig = d.find_element
            def broken(*a, **k):
                d.quit()
                return orig(*a, **k)
            d.find_element = broken
            return d

        def close_browser(self):
            self.bm.close_browser()

    with pytest.raises(RuntimeError, match="stopped responding"):
        make_browser_test_runner(accounts=1, batches=1, seconds_per_batch=0, control=RunControl(),
                                 browser_factory=Closing)()
