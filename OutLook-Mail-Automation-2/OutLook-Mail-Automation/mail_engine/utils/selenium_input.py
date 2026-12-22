"""
Reusable Selenium input helpers.

Small, dependency-light wrappers for the input gestures the automation repeats
across fields (recipients, subject, body). Centralising them keeps every field
behaving identically instead of copy-pasting the same key sequence.
"""

from __future__ import annotations

import time

from selenium.webdriver.common.keys import Keys


def clear_input(element, settle: float = 0.0) -> bool:
    """Select-all + delete to clear a field/box before typing or pasting.

    This is the single definition of "clean the box before paste" used across
    the compose flow (the same gesture the BCC field uses). ``settle`` optionally
    sleeps after clearing — useful right before a clipboard paste so the delete
    is committed first. Never raises; returns False if the gesture failed.
    """
    try:
        # CONTROL must be released before DELETE. Selenium holds a modifier for
        # the rest of one send_keys call, so "CONTROL, 'a', DELETE" sends
        # Ctrl+A then *Ctrl+Delete* — which is "delete one word forward". A
        # plain <input> still ends up empty, but a contenteditable body loses
        # only its first word, leaving the old message behind for the next
        # paste to append to.
        element.send_keys(Keys.CONTROL, "a")
        element.send_keys(Keys.DELETE)
        if settle:
            time.sleep(settle)
        return True
    except Exception as e:  # noqa: BLE001 - best-effort UI gesture
        print(f"⚠️ Field clear failed: {e}")
        return False
