"""Excel-style sender report for the Sender Report prototype. Pure Python, no engine imports, read-only input.

Input records: [{"email", "results": {"YYYY-MM-DD": raw value}}]. Any other field, such as a password, is ignored
and never reaches the report or the export. Raw values are shown exactly as recorded (NEED_VERIFICATION, FAILED, BLOCKED, LIMIT_REACHED or a
number). A number is only "a number was recorded": its meaning is not assumed, so it is never called a success.
"""

import csv

UNAVAILABLE = "unavailable"
# Summary keys; "completed" = the latest recorded value in the range is a number.
SUMMARY_KEYS = ("total", "completed", "blocked", "verification", "limit_reached", "failed", "unavailable", "other")
_BY_STATUS = {"BLOCKED": "blocked", "NEED_VERIFICATION": "verification", "LIMIT_REACHED": "limit_reached",
              "FAILED": "failed"}


def _is_number(v):
    try:
        float(str(v).strip())
        return True
    except ValueError:
        return False


def latest_status(values):
    """Category of the newest recorded value: 'completed', a status key, 'other' or 'unavailable'."""
    for v in reversed(values):
        if v is None or str(v).strip() == "":
            continue
        v = str(v).strip()
        if _is_number(v):
            return "completed"
        return _BY_STATUS.get(v.upper(), "other")
    return UNAVAILABLE


def build(records, date_from="", date_to="", search="", status="all", sort="email"):
    """Report for one campaign: date columns in range, rows with raw values, summary over all senders in range."""
    dates = sorted({d for r in records for d in r.get("results", {})
                    if (not date_from or d >= date_from) and (not date_to or d <= date_to)})
    rows = []
    for r in records:
        values = [r.get("results", {}).get(d) for d in dates]
        rows.append({"email": r["email"], "status": latest_status(values),
                     "values": ["" if v is None else str(v) for v in values]})
    summary = {k: 0 for k in SUMMARY_KEYS}
    summary["total"] = len(rows)
    for row in rows:
        summary[row["status"]] += 1
    s = search.strip().lower()
    shown = [r for r in rows if (status == "all" or r["status"] == status) and (not s or s in r["email"].lower())]
    key = {"status": lambda r: (r["status"], r["email"])}.get(sort, lambda r: r["email"])
    shown.sort(key=key)
    return {"dates": dates, "rows": shown, "summary": summary}


def export_csv(report, path):
    """Excel-compatible CSV (UTF-8 with BOM): Email, Latest status, one column per date. No passwords."""
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["Email", "Latest status", *report["dates"]])
        for r in report["rows"]:
            w.writerow([r["email"], r["status"], *r["values"]])
    return len(report["rows"])
