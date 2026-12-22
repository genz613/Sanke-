"""Synthetic engine for Test mode: no browser, no network, no mail, no file access.

It walks a fixed list of made-up accounts and made-up recipients and honours the
same pause/stop checkpoint as the real engine, so the GUI controls can be
exercised end to end without ever touching a mailbox.
"""

import time

from mail_engine.automation.run_control import control as _control


def make_simulated_runner(accounts=4, batches=5, delay=0.15, control=_control):
    def run(retry_verified=False):
        print("[TEST MODE] Simulated run: synthetic accounts and recipients only, nothing is sent.")
        for a in range(1, accounts + 1):
            if not control.checkpoint(poll=0.05):
                print("[TEST MODE] Stop requested; no new account started.")
                return
            print(f"[TEST MODE] account sim{a}@example.test: signed in (simulated)")
            for b in range(1, batches + 1):
                if not control.checkpoint(poll=0.05):
                    print(f"[TEST MODE] Stop requested after {b - 1} batch(es) for sim{a}@example.test.")
                    return
                print(f"[TEST MODE] sim{a}@example.test batch {b}/{batches}: 10 synthetic recipients (simulated)")
                time.sleep(delay)
        print("[TEST MODE] Simulated run complete.")
    return run
