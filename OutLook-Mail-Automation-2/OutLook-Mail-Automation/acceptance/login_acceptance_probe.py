"""One visible Firefox, one state-mode login, and no compose or Send.

Run from the repository root: python -m acceptance.login_acceptance_probe EMAIL
The password is read from the terminal and never accepted as a command argument.
"""

from __future__ import annotations

import argparse
import json
from getpass import getpass


def _valid_sender_address(email: str) -> bool:
    return bool(email and email.count("@") == 1 and not any(ch.isspace() for ch in email))


def run(email: str, password: str, *, inspect=input) -> dict:
    if not _valid_sender_address(email):
        raise ValueError("One valid dedicated test sender address is required")
    if not password:
        raise ValueError("The test sender password is required")

    from mail_engine.auth import Login
    from mail_engine.browser.browser_manager import BrowserManager
    from mail_engine.config import config

    previous_mode = config.LOGIN_NAVIGATION_MODE
    config.LOGIN_NAVIGATION_MODE = "state"
    manager = None
    try:
        manager = BrowserManager(browser_name="firefox", headless=False, instance_id=900)
        driver = manager.launch_browser()
        if driver is None:
            raise RuntimeError("Firefox did not start")
        login = Login(driver)
        login.outlook_login(email, password)
        telemetry = login.result.as_telemetry()
        observed = inspect(
            "Did you observe any unexpected click? Type YES or NO before Firefox closes: "
        ).strip().upper()
        return {
            "sender": email,
            "state_mode_selected": telemetry["engine"] == "state",
            "transition_trace": telemetry["detail"],
            "final_classification": telemetry["outcome"],
            "mailbox_reached": telemetry["outcome"] == "SUCCESS",
            "verification_or_block_encountered": telemetry["outcome"] in {
                "NEED_VERIFICATION", "BLOCKED"
            },
            "unexpected_click": {"YES": True, "NO": False}.get(observed),
        }
    finally:
        try:
            if manager is not None:
                manager.close_browser()
        finally:
            config.LOGIN_NAVIGATION_MODE = previous_mode


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("email", help="One sender address; password is prompted locally")
    args = parser.parse_args(argv)
    if not _valid_sender_address(args.email):
        parser.error("Replace TEST_SENDER_EMAIL with an actual sender address")
    result = run(args.email, getpass("Test sender password: "))
    print(json.dumps(result, indent=2))
    return 0 if result["mailbox_reached"] and result["unexpected_click"] is False else 1


if __name__ == "__main__":
    raise SystemExit(main())
