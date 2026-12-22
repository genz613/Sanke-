"""The workspace's dashboard snapshot, built from local records only (Qt-free, read-only).

Used twice: for the User Dashboard cards and problem lists, and as the body Automation.exe sends once
at a successful sign-in. The snapshot holds counts and sender e-mail IDs with their states; it never
holds a password, a recipient address, a subject or any message content.

Definitions:
- Total Sender IDs / Total Recipients: valid addresses in each campaign's sender / recipient list file.
- A run is one engine run of one campaign (send_runs). "Last run recipients" = every recipient the
  run processed: confirmed + not confirmed (unknown outcome) + failed (batch rejected, never sent).
  The day's last run is summed over campaigns (one Start works through every campaign in turn).
- Test-mode runs are simulated and never write to automation.db, so they are never counted.
"""

import sqlite3
from contextlib import closing
from datetime import date, timedelta

# The snapshot is built on a worker thread. openpyxl (and lxml under it) must be imported on the main
# thread first: a first import inside a worker later crashed Python with an access violation.
import openpyxl  # noqa: E402,F401

from desktop import recipient_admin, reports, sender_admin
from desktop.workspace_manager import campaign_paths

PROCESSED = ("CONFIRMED", "UNCONFIRMED", "DISPATCH_ARMED", "REJECTED")
PROBLEMS = {"blocked": ("blocked",), "limit_reached": ("limit_reached",),
            "other_problems": ("need_verification", "failed")}
REASONS = {"blocked": "Blocked by Outlook", "need_verification": "Outlook asks for verification",
           "limit_reached": "Daily sending limit reached", "failed": "Sign-in failed",
           "paused": "Paused in Automation.exe", "removed": "Removed from the sender list"}
ATTEMPT_REASONS = {"LOGIN_FAILED": "Sign-in failed", "SESSION_FAILED": "Session failed",
                   "BROWSER_START_FAILED": "Browser did not start", "DAILY_LIMIT": "Daily sending limit reached",
                   "BLOCKED": "Blocked by Outlook", "NEED_VERIFICATION": "Outlook asks for verification"}


def _last_runs(conn, day):
    """{run_id: started_at} of the newest finished-or-stopped run whose local start date is `day`."""
    row = conn.execute("""SELECT id, datetime(started_at, 'localtime') AS at FROM send_runs
        WHERE state != 'ACTIVE' AND date(started_at, 'localtime') = ? ORDER BY started_at DESC LIMIT 1""",
                       (day,)).fetchone()
    return (row["id"], row["at"]) if row else (None, "")


def _latest_run(conn):
    row = conn.execute("""SELECT id, datetime(started_at, 'localtime') AS at FROM send_runs
        WHERE state != 'ACTIVE' ORDER BY started_at DESC LIMIT 1""").fetchone()
    return (row["id"], row["at"]) if row else (None, "")


def _by_sender(conn, where, args):
    marks = ",".join("?" * len(PROCESSED))
    return {r["sender_id"]: r for r in conn.execute(f"""SELECT sender_id,
            sum(recipient_count) AS processed,
            sum(CASE WHEN state='CONFIRMED' THEN recipient_count ELSE 0 END) AS confirmed,
            sum(CASE WHEN state IN ('UNCONFIRMED','DISPATCH_ARMED') THEN recipient_count ELSE 0 END) AS unconfirmed,
            sum(CASE WHEN state='REJECTED' THEN recipient_count ELSE 0 END) AS failed
        FROM send_batches WHERE state IN ({marks}) AND {where} GROUP BY sender_id""", (*PROCESSED, *args))}


def _campaign_db(campaign, today):
    """Per-sender figures from one campaign's automation.db, keyed by lower-case e-mail."""
    db = campaign / reports.DB_NAME
    out = {"senders": {}, "runs": {}}
    if not db.is_file():
        return out
    yesterday = (date.fromisoformat(today) - timedelta(days=1)).isoformat()
    with closing(reports._connect(db)) as conn:
        tables = reports._tables(conn)
        if "senders" not in tables:
            return out
        senders = {s["id"]: s for s in conn.execute(
            "SELECT id, email, status, restriction, status_date, active, source_present FROM senders")}
        empty = {}
        if {"send_runs", "send_batches"} <= tables:
            day_col = reports.LOCAL.format(col="coalesce(finished_at, created_at)")
            runs = {"latest": _latest_run(conn), "today": _last_runs(conn, today),
                    "yesterday": _last_runs(conn, yesterday)}
            per_run = {k: _by_sender(conn, "run_id=?", (rid,)) if rid else empty for k, (rid, _) in runs.items()}
            day_rows = _by_sender(conn, f"{day_col}=?", (today,))
            month_rows = _by_sender(conn, f"substr({day_col},1,7)=?", (today[:7],))
            last_batch = {r[0]: r[1] for r in conn.execute("""SELECT sender_id,
                max(datetime(coalesce(finished_at, created_at), 'localtime')) FROM send_batches GROUP BY sender_id""")}
            out["runs"] = {k: {"at": at, "rows": per_run[k]} for k, (_, at) in runs.items()}
        else:
            per_run, day_rows, month_rows, last_batch = {"latest": empty}, empty, empty, {}
        attempt = {}
        if "sender_attempts" in tables:
            for a in conn.execute("""SELECT sender_id, outcome, datetime(ended_at, 'localtime') AS at
                    FROM sender_attempts WHERE outcome IS NOT NULL ORDER BY ended_at"""):
                attempt[a["sender_id"]] = (a["outcome"], a["at"])          # newest wins
        events = {}
        if "entity_events" in tables:
            events = {r[0]: r[1] for r in conn.execute("""SELECT entity_id, max(datetime(created_at, 'localtime'))
                FROM entity_events WHERE entity_type='senders' GROUP BY entity_id""")}
        for sid, s in senders.items():
            state = reports.sender_state(s, today)
            outcome, attempt_at = attempt.get(sid, (None, None))
            reason = ""
            if state in REASONS and state not in ("paused",):
                reason = ATTEMPT_REASONS.get(outcome) if state == "failed" and outcome else REASONS[state]
            activity = max((v for v in (last_batch.get(sid), attempt_at, events.get(sid)) if v), default="")
            out["senders"][s["email"].lower()] = {
                "state": state, "failure_reason": reason or "", "last_activity": (activity or "")[:16],
                "last_run_recipients": (per_run["latest"].get(sid) or {"processed": 0})["processed"] or 0,
                "today_recipients": (day_rows.get(sid) or {"processed": 0})["processed"] or 0,
                "month_recipients": (month_rows.get(sid) or {"processed": 0})["processed"] or 0}
    return out


def _run_totals(rows):
    keys = ("processed", "confirmed", "unconfirmed", "failed")
    return {k: sum((r[k] or 0) for r in rows.values()) for k in keys}


def build(root, today=None):
    """The whole workspace: totals plus one row per sender account. Unreadable campaigns are skipped."""
    today = today or date.today().isoformat()
    senders, recipients = [], 0
    run = {"today": [], "yesterday": [], "latest": []}
    for name, campaign in campaign_paths(root).items():
        try:
            listed = sender_admin.list_senders(campaign, today)
        except (sender_admin.SenderAdminError, OSError, sqlite3.Error, ValueError):
            listed = []
        try:
            recipients += recipient_admin.list_summary(campaign)["valid"]
        except (recipient_admin.RecipientAdminError, OSError, sqlite3.Error, ValueError):
            pass
        try:
            db = _campaign_db(campaign, today)
        except sqlite3.Error:
            db = {"senders": {}, "runs": {}}
        for k in run:
            if k in db["runs"]:
                run[k].append(db["runs"][k])
        for s in listed:
            info = db["senders"].get(s["email"].lower(), {})
            senders.append({"campaign": name, "email": s["email"], "status": s["state"],
                            "in_list": s["in_list"],
                            "failure_reason": info.get("failure_reason", ""),
                            "last_activity": info.get("last_activity", ""),
                            "last_run_recipients": info.get("last_run_recipients", 0),
                            "today_recipients": info.get("today_recipients", 0),
                            "month_recipients": info.get("month_recipients", 0)})
    latest = {k: 0 for k in ("processed", "confirmed", "unconfirmed", "failed")}
    latest_at = ""
    for r in run["latest"]:
        t = _run_totals(r["rows"])
        latest = {k: latest[k] + t[k] for k in latest}
        latest_at = max(latest_at, r["at"] or "")
    count = lambda states: sum(s["status"] in states for s in senders)  # noqa: E731
    totals = {
        "sender_ids": sum(s["in_list"] for s in senders),
        "recipients": recipients,
        "today_last_run_recipients": sum(_run_totals(r["rows"])["processed"] for r in run["today"]),
        "previous_day_last_run_recipients": sum(_run_totals(r["rows"])["processed"] for r in run["yesterday"]),
        "last_run_recipients": latest["processed"], "last_run_confirmed": latest["confirmed"],
        "last_run_unconfirmed": latest["unconfirmed"], "last_run_failed": latest["failed"],
        "last_run_at": latest_at[:16],
        "today_recipients": sum(s["today_recipients"] for s in senders),
        "month_recipients": sum(s["month_recipients"] for s in senders),
        **{k: count(states) for k, states in PROBLEMS.items()},
    }
    return {"totals": totals, "senders": senders}


def problem_list(snapshot, kind, search=""):
    """Senders behind one problem card (blocked | limit_reached | other_problems), filtered by search text."""
    states = PROBLEMS[kind]
    needle = search.strip().lower()
    return [s for s in snapshot.get("senders", []) if s["status"] in states
            and (not needle or needle in s["email"].lower() or needle in s["failure_reason"].lower())]


def payload(snapshot, generated_at):
    """The body for POST /stats/snapshot: the server refuses any field not listed here."""
    keep = ("campaign", "email", "status", "last_run_recipients", "today_recipients", "month_recipients",
            "failure_reason", "last_activity")
    return {"generated_at": generated_at, "totals": dict(snapshot["totals"]),
            "senders": [{k: s[k] for k in keep} for s in snapshot["senders"]][:5000]}
