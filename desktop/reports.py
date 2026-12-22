"""Read-only sender reports from each campaign's own automation.db (Qt-free).

Sources, all written by the engine itself:
- send_batches: CONFIRMED = Outlook confirmed the send of that batch (recipient_count recipients).
  UNCONFIRMED = sent but not proven; REJECTED = never sent. Nothing here proves delivery.
- sender_attempts: per-attempt outcomes (login/session failures, DAILY_LIMIT, BLOCKED, ...). Empty unless
  the engine's sender accounting is active, so attempt-based counts can legitimately be 0.
- entity_events: when a sender was restricted (BLOCKED / NEED_VERIFICATION).
- senders: the current state of each account.

Test-mode (simulated) runs never write to automation.db, so they can never be counted here.
Databases are opened with mode=ro: no migration, no locks taken, no engine connection reused.
"""

import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path

from desktop.workspace_manager import campaign_paths

DB_NAME = "automation.db"
LOCAL = "date({col}, 'localtime')"           # engine timestamps are UTC (CURRENT_TIMESTAMP)

ATTEMPT_COLUMNS = {
    "login_failures": ("LOGIN_FAILED",),
    "session_failures": ("SESSION_FAILED", "BROWSER_START_FAILED"),
    "limit_reached": ("DAILY_LIMIT",),
    "blocked": ("BLOCKED",),
    "need_verification": ("NEED_VERIFICATION",),
}
COUNT_KEYS = ("confirmed_recipients", "confirmed_messages", "unconfirmed_recipients", "rejected_batches",
              *ATTEMPT_COLUMNS)
STATES = ("ready", "completed", "limit_reached", "blocked", "need_verification", "failed", "paused", "removed")


def campaign_databases(root):
    """[(campaign_name, db_path)] for every campaign folder in the workspace root that has a database."""
    return [(name, p / DB_NAME) for name, p in campaign_paths(root).items() if (p / DB_NAME).is_file()]


def _connect(db_path):
    conn = sqlite3.connect(f"{Path(db_path).resolve().as_uri()}?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def _tables(conn):
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _period(period):
    """('day', 'YYYY-MM-DD') or ('month', 'YYYY-MM') -> (prefix length, value)."""
    kind, value = period
    if kind == "day":
        date.fromisoformat(value)
        return 10, value
    if kind == "month":
        date.fromisoformat(value + "-01")
        return 7, value
    raise ValueError("period must be ('day', 'YYYY-MM-DD') or ('month', 'YYYY-MM')")


def sender_state(row, today=None):
    """One display state per account from the engine's own columns."""
    today = today or date.today().isoformat()
    status = (row["restriction"] or row["status"] or "").upper()
    if not row["source_present"]:
        return "removed"
    if not row["active"]:
        return "paused"
    if status == "BLOCKED":
        return "blocked"
    if status == "NEED_VERIFICATION":
        return "need_verification"
    if row["status_date"] == today and status.startswith("L("):
        return "limit_reached"
    if row["status_date"] == today and (status.isdigit() or status.startswith(("R(", "USED"))):
        return "completed"
    if status in ("FAILED", "NOT_LOGINED"):
        return "failed"
    return "ready"


def _blank():
    return dict.fromkeys(COUNT_KEYS, 0)


def sender_report(db_path, period, today=None):
    """Per-sender rows for one day or month, plus every account's current state."""
    width, value = _period(period)
    with closing(_connect(db_path)) as conn:
        tables = _tables(conn)
        if "senders" not in tables:
            return []
        rows = {}
        for s in conn.execute("SELECT id, email, status, restriction, status_date, active, source_present "
                              "FROM senders ORDER BY coalesce(original_row, 1e9), id"):
            row = rows[s["id"]] = {"id": s["id"], "email": s["email"], "state": sender_state(s, today), **_blank()}
            # The engine's own per-day marker counts even when sender accounting is off (no attempt rows).
            status = (s["status"] or "").upper()
            if (s["status_date"] or "")[:width] == value:
                if status.startswith("L("):
                    row["limit_reached"] = 1
                elif status in ("FAILED", "NOT_LOGINED"):
                    row["login_failures"] = 1
        if "send_batches" in tables:
            day = LOCAL.format(col="coalesce(finished_at, created_at)")
            for b in conn.execute(f"""SELECT sender_id,
                    sum(state='CONFIRMED') AS confirmed_messages,
                    sum(CASE WHEN state='CONFIRMED' THEN recipient_count ELSE 0 END) AS confirmed_recipients,
                    sum(CASE WHEN state IN ('UNCONFIRMED','DISPATCH_ARMED') THEN recipient_count ELSE 0 END)
                        AS unconfirmed_recipients,
                    sum(state='REJECTED') AS rejected_batches
                FROM send_batches WHERE substr({day},1,?)=? GROUP BY sender_id""", (width, value)):
                if b["sender_id"] in rows:
                    rows[b["sender_id"]].update({k: b[k] or 0 for k in b.keys() if k != "sender_id"})
        if "sender_attempts" in tables:
            for key, outcomes in ATTEMPT_COLUMNS.items():
                marks = ",".join("?" * len(outcomes))
                for a in conn.execute(f"""SELECT sender_id, count(*) AS n FROM sender_attempts
                        WHERE outcome IN ({marks}) AND substr(business_date,1,?)=? GROUP BY sender_id""",
                                      (*outcomes, width, value)):
                    if a["sender_id"] in rows:                # attempts include the status marker: no double count
                        rows[a["sender_id"]][key] = max(rows[a["sender_id"]][key], a["n"])
        if "entity_events" in tables:
            # Restrictions recorded outside accounting (spreadsheet import, legacy runs); never double-count.
            day = LOCAL.format(col="created_at")
            for e in conn.execute(f"""SELECT entity_id, new_value, count(*) AS n FROM entity_events
                    WHERE entity_type='senders' AND action='restricted' AND substr({day},1,?)=?
                    GROUP BY entity_id, new_value""", (width, value)):
                key = {"BLOCKED": "blocked", "NEED_VERIFICATION": "need_verification"}.get(e["new_value"])
                if key and e["entity_id"] in rows:
                    rows[e["entity_id"]][key] = max(rows[e["entity_id"]][key], e["n"])
        return list(rows.values())


def totals(rows):
    """Sum of the count columns of sender_report rows, plus how many accounts are in each state."""
    out = _blank()
    out.update({f"state_{s}": 0 for s in STATES})
    for r in rows:
        for k in COUNT_KEYS:
            out[k] += r[k]
        out[f"state_{r['state']}"] += 1
    out["senders"] = len(rows)
    return out


def series(db_path, kind, value):
    """Confirmed recipients/messages per day of a month (kind='month', 'YYYY-MM') or per month of a
    year (kind='year', 'YYYY'), oldest first. Days/months without batches are omitted."""
    width = {"month": 10, "year": 7}[kind]
    with closing(_connect(db_path)) as conn:
        if "send_batches" not in _tables(conn):
            return []
        day = LOCAL.format(col="coalesce(finished_at, created_at)")
        return [dict(r) for r in conn.execute(f"""SELECT substr({day},1,?) AS bucket,
                sum(CASE WHEN state='CONFIRMED' THEN recipient_count ELSE 0 END) AS confirmed_recipients,
                sum(state='CONFIRMED') AS confirmed_messages, sum(state='REJECTED') AS rejected_batches
            FROM send_batches WHERE substr({day},1,?)=? GROUP BY bucket ORDER BY bucket""",
                                            (width, len(value), value))]


CHART_KINDS = ("week", "month", "year")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def chart_buckets(kind, anchor):
    """(label, [(bucket_key, short_label)]) for the week (Mon-Sun), month (days) or year (months) that
    contains `anchor` ('YYYY-MM-DD'). bucket_key is a local date ('YYYY-MM-DD') or month ('YYYY-MM')."""
    d = date.fromisoformat(anchor)
    if kind == "week":
        start = date.fromordinal(d.toordinal() - d.weekday())
        days = [date.fromordinal(start.toordinal() + i) for i in range(7)]
        return (f"{days[0]:%d %b} – {days[-1]:%d %b %Y}",
                [(x.isoformat(), f"{x:%a} {x.day}") for x in days])
    if kind == "month":
        n = (date(d.year + d.month // 12, d.month % 12 + 1, 1) - date(d.year, d.month, 1)).days
        return f"{d:%B %Y}", [(f"{d:%Y-%m}-{i:02d}", str(i)) for i in range(1, n + 1)]
    if kind == "year":
        return str(d.year), [(f"{d.year}-{m:02d}", _MONTHS[m - 1]) for m in range(1, 13)]
    raise ValueError("kind must be week, month or year")


def chart(root, kind, anchor, campaign=""):
    """Recipients processed per bucket, from send_batches of every campaign (or one), split into
    confirmed (Outlook confirmed the send), unconfirmed (outcome unknown) and failed (batch rejected,
    never sent). Simulated test-mode runs never write send_batches, so they can never appear here."""
    label, buckets = chart_buckets(kind, anchor)
    width = 7 if kind == "year" else 10
    keys = [k for k, _ in buckets]
    values = {k: {"confirmed": 0, "unconfirmed": 0, "failed": 0} for k in keys}
    day = LOCAL.format(col="coalesce(finished_at, created_at)")
    for name, db in campaign_databases(root):
        if campaign and name != campaign:
            continue
        try:
            with closing(_connect(db)) as conn:
                if "send_batches" not in _tables(conn):
                    continue
                for r in conn.execute(f"""SELECT substr({day},1,?) AS bucket,
                        sum(CASE WHEN state='CONFIRMED' THEN recipient_count ELSE 0 END) AS confirmed,
                        sum(CASE WHEN state IN ('UNCONFIRMED','DISPATCH_ARMED') THEN recipient_count ELSE 0 END)
                            AS unconfirmed,
                        sum(CASE WHEN state='REJECTED' THEN recipient_count ELSE 0 END) AS failed
                    FROM send_batches WHERE substr({day},1,?) BETWEEN ? AND ? GROUP BY bucket""",
                                      (width, width, keys[0], keys[-1])):
                    if r["bucket"] in values:
                        for k in ("confirmed", "unconfirmed", "failed"):
                            values[r["bucket"]][k] += r[k] or 0
        except sqlite3.Error:
            continue                                  # unreadable or busy database: skip, never crash
    rows = [{"key": k, "label": short, **values[k]} for k, short in buckets]
    total = {k: sum(r[k] for r in rows) for k in ("confirmed", "unconfirmed", "failed")}
    return {"kind": kind, "anchor": anchor, "label": label, "campaign": campaign, "buckets": rows,
            "totals": dict(total, processed=sum(total.values()))}


def recent_activity(db_path, limit=20):
    """Newest engine events (account restrictions, removals, batch results), newest first, local time."""
    with closing(_connect(db_path)) as conn:
        tables = _tables(conn)
        items = []
        if "entity_events" in tables and "senders" in tables:
            items += [dict(r) for r in conn.execute("""
                SELECT datetime(e.created_at, 'localtime') AS at, s.email AS sender,
                    e.action || CASE WHEN e.new_value IS NOT NULL THEN ': ' || e.new_value ELSE '' END AS what
                FROM entity_events e JOIN senders s ON s.id=e.entity_id
                WHERE e.entity_type='senders' ORDER BY e.id DESC LIMIT ?""", (limit,))]
        if "send_batches" in tables and "senders" in tables:
            items += [dict(r) for r in conn.execute("""
                SELECT datetime(coalesce(b.finished_at, b.created_at), 'localtime') AS at,
                    s.email AS sender,
                    'batch ' || lower(b.state) || ' (' || b.recipient_count || ' recipients)' AS what
                FROM send_batches b JOIN senders s ON s.id=b.sender_id
                WHERE b.state IN ('CONFIRMED','UNCONFIRMED','REJECTED') ORDER BY b.rowid DESC LIMIT ?""",
                                                    (limit,))]
        return sorted(items, key=lambda i: i["at"] or "", reverse=True)[:limit]


def workspace_totals(root, period, today=None):
    """Counts only, summed over every campaign of the root. Safe to share: no addresses, names or content."""
    rows = []
    for _, db in campaign_databases(root):
        try:
            rows += sender_report(db, period, today)
        except sqlite3.Error:
            continue                                  # unreadable or busy database: skip, never crash
    return totals(rows)


def dashboard(root, today=None):
    """Dashboard data for the whole workspace: today's and this month's totals, sender state counts,
    confirmed recipients per day of this month, and the newest engine events across campaigns."""
    today = today or date.today().isoformat()
    month = today[:7]
    out = {"today": workspace_totals(root, ("day", today), today),
           "month": workspace_totals(root, ("month", month), today)}
    per_day, activity = {}, []
    for name, db in campaign_databases(root):
        try:
            for r in series(db, "month", month):
                per_day[r["bucket"]] = per_day.get(r["bucket"], 0) + (r["confirmed_recipients"] or 0)
            activity += [dict(a, campaign=name) for a in recent_activity(db, 12)]
        except sqlite3.Error:
            continue                                  # unreadable or busy database: skip, never crash
    out["daily"] = [{"day": d, "value": per_day.get(f"{month}-{d:02d}", 0)} for d in range(1, int(today[8:10]) + 1)]
    out["activity"] = sorted(activity, key=lambda a: a["at"] or "", reverse=True)[:12]
    out["campaigns"] = len(campaign_databases(root))
    return out
