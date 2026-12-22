"""One sender, recipient-chip replacement in a draft, and no Send.

Run: python -m acceptance.compose_chip_probe SENDER OLD_TO OLD_BCC NEW_TO NEW_BCC
Use only owned test addresses. The browser remains visible for human inspection.
"""

from __future__ import annotations

import argparse
from getpass import getpass

def _addresses(values: tuple[str, ...]) -> None:
    if len(set(v.casefold() for v in values)) != len(values):
        raise ValueError("Sender, old, and new addresses must be distinct")
    if any("@" not in v or not v.strip() for v in values):
        raise ValueError("All addresses must be nonempty email addresses")


def run(sender: str, password: str, old_to: str, old_bcc: str,
        new_to: str, new_bcc: str, *, inspect=input) -> bool:
    _addresses((sender, old_to, old_bcc, new_to, new_bcc))
    if not password:
        raise ValueError("A sender password is required")

    from mail_engine.auth import Login, LoginUtils
    from mail_engine.browser.browser_manager import BrowserManager
    from mail_engine.config import config
    from mail_engine.locators import Locators
    from mail_engine.automation.sender_worker import MailSender

    class NoSendLocators(Locators):
        _send_keys = frozenset({"SEND_BUTTON", "ATTACHMENT_REMINDER_SEND"})

        def get_locators(self, key):
            if key in self._send_keys:
                raise RuntimeError("The chip probe cannot resolve a Send control")
            return super().get_locators(key)

    class NoSendMailSender(MailSender):
        def _click_send(self, *args, **kwargs):
            raise RuntimeError("The chip probe cannot invoke Send")

    previous_mode = config.LOGIN_NAVIGATION_MODE
    config.LOGIN_NAVIGATION_MODE = "state"
    manager = None
    draft_opened = False
    passed = False
    try:
        manager = BrowserManager(browser_name="firefox", headless=False, instance_id=901)
        driver = manager.launch_browser()
        if driver is None:
            raise RuntimeError("Firefox did not start")
        login = Login(driver)
        if not login.outlook_login(sender, password):
            print(login.result.as_telemetry())
            return False

        compose = NoSendMailSender.__new__(NoSendMailSender)
        compose.driver = driver
        compose.loc = NoSendLocators()
        compose.utils = LoginUtils(driver)
        compose._recovery_enabled = False
        compose._mailbox_recoveries = 0
        if not compose._start_new_mail():
            raise RuntimeError("No usable compose editor")
        draft_opened = True

        if not compose._fill_recipient_field("TO_FIELD", old_to):
            raise RuntimeError("Could not seed the old To recipient")
        if not compose._fill_recipient_field("BCC_FIELD", old_bcc):
            raise RuntimeError("Could not seed the old Bcc recipient")
        seeded = inspect(
            "Inspect the draft: type SEEN only if BOTH old recipient chips are visible: "
        )
        if seeded.strip() == "SEEN":
            if not compose._fill_recipient_field("TO_FIELD", new_to):
                raise RuntimeError("Could not replace the To recipient")
            if not compose._fill_recipient_field("BCC_FIELD", new_bcc):
                raise RuntimeError("Could not replace the Bcc recipient")
            answer = inspect(
                "Inspect rendered To/Bcc chips: no OLD addresses, exactly the NEW addresses. "
                "Type PASS only if true: "
            )
            passed = answer.strip() == "PASS"
    finally:
        try:
            if draft_opened:
                discarded = inspect(
                    "Discard the test draft in Outlook now, then type DISCARDED: "
                )
                passed = passed and discarded.strip() == "DISCARDED"
        finally:
            try:
                if manager is not None:
                    manager.close_browser()
            finally:
                config.LOGIN_NAVIGATION_MODE = previous_mode
    return passed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("sender", "old_to", "old_bcc", "new_to", "new_bcc"):
        parser.add_argument(name)
    args = parser.parse_args(argv)
    try:
        _addresses((args.sender, args.old_to, args.old_bcc, args.new_to, args.new_bcc))
    except ValueError as exc:
        parser.error(str(exc))
    passed = run(args.sender, getpass("Test sender password: "), args.old_to,
                 args.old_bcc, args.new_to, args.new_bcc)
    print("Chip probe passed by operator inspection." if passed
          else "Chip probe not accepted; do not run the one-message Send stage.")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
