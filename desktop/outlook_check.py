"""Outlook check (no sending), started from Automation.exe (Logs page).

For one account the user owns, typed in the app (the password is kept only in memory for
this check and never saved, logged or sent anywhere but Microsoft's sign-in page):
  1. Firefox is started by the engine's BrowserManager (no proxies, visible window),
  2. the engine's Login signs in; CAPTCHA / verification screens are only detected, and the
     check then waits for the user to finish them by hand in the Firefox window,
  3. New mail is opened and a synthetic subject and body are typed by the engine's compose
     code, which stops before Send (MailSender._compose_and_send(send=False)),
  4. the draft is looked for in Drafts, then Firefox is closed and cleanup is checked.
The sign-in outcome is written with the engine's SenderManager to a one-sender check
campaign under <app folder>\\checks (never inside the campaign workspace, so no run can
pick it up). A JSON report with timings and outcomes, no password or mailbox content, is
written next to it.
"""

import csv
import json
import os
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

from mail_engine.automation.run_control import control as _control

CAMPAIGN = "Outlook Check"
MAILBOX_HOSTS = {"outlook.live.com", "outlook.office.com", "outlook.office365.com"}


class FirefoxMissing(RuntimeError):
    pass


def firefox_path():
    from mail_engine.browser.browser_detector import detect_browser
    return detect_browser("firefox")


def require_firefox():
    if not firefox_path():
        raise FirefoxMissing("Firefox is not installed on this computer. Install Mozilla Firefox "
                             "(free, from mozilla.org), then try again.")


def _prepare_campaign(check_root, email):
    """One-sender campaign imported by the engine. The password column stays empty."""
    from mail_engine.config import config
    from mail_engine.stats import DatabaseManager
    from mail_engine.stats.stats_manager import SyncManager
    from mail_engine.templates import ContentManager

    camp = Path(check_root) / CAMPAIGN
    (camp / "Body").mkdir(parents=True, exist_ok=True)
    (camp / "synthetic_subjects.txt").write_text("Synthetic subject\n", encoding="utf-8")
    (camp / "Body" / "synthetic_body.md").write_text("Synthetic body\n", encoding="utf-8")
    sp, rp = camp / "sender_list.csv", camp / "recipient_list.csv"
    with open(sp, "w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerows([["Email", "Password", "Status"], [email, "", ""]])
    with open(rp, "w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerows([["Email", "Status"], ["nobody@example.test", ""]])
    DatabaseManager.reset_instance()
    ContentManager.reset_instance()
    for k, v in {"DB_PATH": str(camp / "automation.db"), "ACTIVE_FOLDER": camp.name, "DATA_DIR": str(camp),
                 "SENDER_EXCEL_PATH": str(sp), "RECIPIENT_EXCEL_PATH": str(rp)}.items():
        setattr(config, k, v)
    sync = SyncManager()
    sync.import_from_excel()
    return sync.db.fetch_one("SELECT id FROM senders WHERE lower(email)=lower(?)", (email,))["id"]


def _mailbox_open(driver):
    try:
        url = urlparse(driver.current_url or "")
    except Exception:
        return False
    return url.hostname in MAILBOX_HOSTS and url.path.lower().startswith(("/mail", "/owa"))


def _drafts_url(driver):
    host = urlparse(driver.current_url).hostname
    return f"https://{host}/mail/0/drafts" if host == "outlook.live.com" else f"https://{host}/mail/drafts"


def run_outlook_check(email, password, check_root, verify_wait=600, control=_control, browser_factory=None):
    """Returns the report dict. ``password`` is used once for the sign-in and then dropped."""
    from mail_engine.automation import proxy_handler
    from mail_engine.config import config

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out = Path(check_root) / "reports" / f"outlook-check-{stamp}"
    out.mkdir(parents=True, exist_ok=True)
    report = {"started": stamp, "sent": False, "steps": [], "errors": []}

    def step(name, ok, started, **extra):
        report["steps"].append({"step": name, "ok": bool(ok), "seconds": round(time.monotonic() - started, 1), **extra})
        note = ", ".join(f"{k}={v}" for k, v in extra.items() if v not in (None, "", [], False))
        print(f"[CHECK] {'PASS' if ok else 'FAIL'}: {name} ({report['steps'][-1]['seconds']} s){'; ' + note if note else ''}")

    print("[CHECK] Outlook check (no sending): nothing will be sent.")
    require_firefox()
    proxy_handler.USE_PROXIES = False
    config.HEADLESS = False
    config.TO_FIELD = False
    sender_id = _prepare_campaign(check_root, email)

    from mail_engine.auth.login_checker import Login
    from mail_engine.auth.login_utils import LoginUtils
    from mail_engine.automation.sender_worker import MailSender
    from mail_engine.browser.browser_manager import BrowserManager
    from mail_engine.locators import Locators
    from mail_engine.sender.sender_manager import SenderManager

    senders = SenderManager()
    bm = (browser_factory or (lambda: BrowserManager(headless=False)))()
    driver = None
    try:
        t = time.monotonic()
        driver = bm.launch_browser()
        step("Firefox started", driver is not None, t,
             version=(driver.capabilities.get("browserVersion") if driver else None))
        if driver is None:
            raise RuntimeError("Firefox could not be started (see the lines above).")

        t = time.monotonic()
        login = Login(driver)
        ok = login.outlook_login(email, password)
        password = None
        res = login.result
        step("Sign-in through the engine", ok, t, blocked=res.blocked,
             verification=res.verification_kind or res.needs_verification)
        if login.account_blocked:
            senders.mark_sender_blocked(sender_id)
            report["recorded_status"] = "BLOCKED"
            return report
        if login.needs_verification:
            senders.mark_sender_need_verification(sender_id)
            report["recorded_status"] = "NEED_VERIFICATION"
            print(f"[CHECK] Microsoft asks for verification. Finish it yourself in the Firefox window; "
                  f"the check waits up to {verify_wait // 60} minutes (Stop ends it).")
            t = time.monotonic()
            while (time.monotonic() - t < verify_wait and not control.stop_requested
                   and not _mailbox_open(driver)):
                time.sleep(2)
            ok = _mailbox_open(driver)
            step("Mailbox open after your verification", ok, t)
        elif not ok:
            senders.mark_sender_not_logined(sender_id)
            report["recorded_status"] = "NOT_LOGINED"
            return report
        else:
            senders.mark_sender_logged_in(sender_id)
            report["recorded_status"] = "LOGGED_IN"
        if not ok or control.stop_requested:
            return report

        mail = MailSender.__new__(MailSender)
        mail.driver, mail.utils, mail.loc = driver, LoginUtils(driver), Locators()
        mail._recovery_enabled, mail._mailbox_recoveries, mail.current_email = False, 0, email
        subject = f"Automation draft check {stamp} (synthetic, not sent)"
        t = time.monotonic()
        result = mail._compose_and_send("", email, subject,
                                        "Synthetic body written by the Outlook check. This message was never sent.",
                                        check_limit=True, send=False)
        step("New mail opened, Bcc / Subject / Body filled and checked, Send NOT clicked",
             result == "DRAFT_READY", t, result=str(result))
        report["draft_subject"] = subject
        if result != "DRAFT_READY":
            return report

        t = time.monotonic()
        time.sleep(8)  # Outlook autosaves the open draft
        try:
            driver.get(_drafts_url(driver))
        except Exception as exc:  # e.g. a leave-page dialog
            report["errors"].append(f"opening Drafts: {type(exc).__name__}")
            try:
                driver.switch_to.alert.accept()
            except Exception:
                pass
        found, end = False, time.monotonic() + 45
        while not found and time.monotonic() < end and not control.stop_requested:
            try:
                found = stamp in (driver.page_source or "")
            except Exception:
                pass
            time.sleep(1.5)
        step("Draft saved in Drafts", found, t, subject=subject)
        report["ok"] = found
        return report
    except Exception as exc:
        report["errors"].append(f"{type(exc).__name__}: {str(exc)[:300]}")
        raise
    finally:
        password = None
        t = time.monotonic()
        profile = getattr(bm, "profile_dir", None)
        bm.close_browser()
        time.sleep(2)
        import psutil
        leftovers = []
        for p in psutil.process_iter(["name", "cmdline"]):
            try:
                if profile and any(profile in (c or "") for c in (p.info["cmdline"] or [])):
                    leftovers.append(p.info["name"])
            except Exception:
                pass
        if driver is not None:
            step("Firefox closed and its temporary profile removed",
                 not leftovers and not (profile and os.path.exists(profile)), t, leftovers=leftovers)
        try:
            from mail_engine.stats import DatabaseManager
            row = DatabaseManager().fetch_one("SELECT COALESCE(restriction, status) AS s FROM senders WHERE id=?",
                                              (sender_id,))
            report["status_in_database"] = row["s"] if row else None
        except Exception as exc:
            report["errors"].append(f"reading status: {type(exc).__name__}")
        (out / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(f"[CHECK] Recorded sender status: {report.get('status_in_database')}. Report: {out / 'report.json'}")
