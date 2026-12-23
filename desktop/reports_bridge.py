"""QML bridge for the Reports page: one campaign, one day or month, per-sender rows (read-only)."""

import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory

from PySide6.QtCore import Property, QObject, QTimer, Signal, Slot

from desktop import reports, sender_admin, workspace_snapshot
from desktop.workspace_manager import campaign_paths

STATE_LABELS = {
    "ready": "Ready", "completed": "Completed today", "limit_reached": "Limit reached today",
    "blocked": "Blocked", "need_verification": "Needs verification", "failed": "Failed / not signed in",
    "paused": "Paused", "removed": "Removed from list", "new": "Not used yet",
}


def _shift_month(value, delta):
    y, m = map(int, value.split("-"))
    m += delta
    y, m = y + (m - 1) // 12, (m - 1) % 12 + 1
    return f"{y:04d}-{m:02d}"


def _build_dashboard(root, today):
    """Reads every list and database in the workspace; about a second for a 50,000-row Excel list."""
    data, snapshot = reports.dashboard(root, today), workspace_snapshot.build(root, today)
    if data:
        data["cards"] = snapshot["totals"]               # User Dashboard cards: local workspace files only
    return data, snapshot


class ReportsBridge(QObject):
    changed = Signal()
    dashboardChanged = Signal()

    def __init__(self, root_provider, parent=None, today=None, report_unlocked=lambda: False,
                 engine_idle=lambda: True, background=False):
        super().__init__(parent)
        self._report_unlocked = report_unlocked
        self._engine_idle = engine_idle
        self._chart, self._chart_kind, self._chart_campaign = {}, "week", ""
        self._chart_anchor = ""                      # "" follows today, also after midnight
        self._root_provider = root_provider          # returns the signed-in workspace root, or "" when none
        self._today = today                          # injectable for tests
        self._campaigns, self._campaign = [], ""
        self._kind, self._value, self._seen_day = "day", self._now(), self._now()
        self._pool = ThreadPoolExecutor(max_workers=1) if background else None
        self._future, self._future_root, self._again = None, "", False
        self._timer = QTimer(self)
        self._timer.setInterval(40)
        self._timer.timeout.connect(self._finish)
        self._rows, self._summary, self._series, self._activity = [], reports.totals([]), [], []
        self._message = ""
        self._dashboard = {}
        self._snapshot = {"totals": {}, "senders": []}

    def _now(self):
        return self._today or date.today().isoformat()

    # ------------------------------------------------------------- properties
    @Property("QVariantList", notify=changed)
    def campaigns(self):
        return [name for name, _ in self._campaigns]

    @Property(str, notify=changed)
    def campaign(self):
        return self._campaign

    @Property(str, notify=changed)
    def periodKind(self):
        return self._kind

    @Property(str, notify=changed)
    def periodLabel(self):
        if self._kind == "day":
            return date.fromisoformat(self._value).strftime("%d %b %Y")
        return date.fromisoformat(self._value + "-01").strftime("%B %Y")

    @Property("QVariantList", notify=changed)
    def rows(self):
        return self._rows

    @Property("QVariantMap", notify=changed)
    def summary(self):
        return self._summary

    @Property("QVariantList", notify=changed)
    def series(self):
        return self._series

    @Property("QVariantList", notify=changed)
    def activity(self):
        return self._activity

    @Property(str, notify=changed)
    def message(self):
        return self._message

    @Property("QVariantMap", notify=dashboardChanged)
    def dashboard(self):
        return self._dashboard

    # ------------------------------------------------------------------ slots
    @Slot()
    def refreshDashboard(self):
        """Whole-workspace figures for the Dashboard page; empty (all zeros) before sign-in."""
        root = self._root_provider()
        if not root:
            self._show({}, {"totals": {}, "senders": []})
        elif self._pool is None:
            self._show(*_build_dashboard(root, self._now()))
        elif self._future is not None:
            self._again = True                           # one more pass after the current one
        else:
            self._future_root = root
            self._future = self._pool.submit(_build_dashboard, root, self._now())
            self._timer.start()
            if not self._chart:
                self._reload_chart()                     # quick; the slower lists follow

    def _finish(self):
        if not self._future.done():
            return
        self._timer.stop()
        future, self._future = self._future, None
        again, self._again = self._again, False
        if self._root_provider() == self._future_root:   # not signed out or switched meanwhile
            self._show(*future.result())
        if again:
            self.refreshDashboard()

    def _show(self, data, snapshot):
        self._dashboard, self._snapshot = data, snapshot
        self._reload_chart()                             # emits dashboardChanged

    @Slot(str, str, result="QVariantList")
    def problems(self, kind, search):
        """Senders behind a Blocked / Limit Reached / Other Problems card, filtered by the search text."""
        if kind not in workspace_snapshot.PROBLEMS:
            return []
        return [dict(s, label=STATE_LABELS.get(s["status"], s["status"]))
                for s in workspace_snapshot.problem_list(self._snapshot, kind, search)]

    # ------------------------------------------------- dashboard graph and lists
    @Property("QVariantMap", notify=dashboardChanged)
    def chart(self):
        return self._chart

    @Property("QVariantList", notify=dashboardChanged)
    def chartCampaigns(self):
        root = self._root_provider()
        return [name for name, _ in reports.campaign_databases(root)] if root else []

    def _reload_chart(self):
        root = self._root_provider()
        self._chart = (reports.chart(root, self._chart_kind, self._chart_anchor or self._now(),
                                     self._chart_campaign) if root else {})
        self.dashboardChanged.emit()

    @Slot(str)
    def setChartKind(self, kind):
        if kind in reports.CHART_KINDS:
            self._chart_kind = kind
            self._reload_chart()

    @Slot(int)
    def shiftChart(self, delta):
        """Previous (-1) or next (+1) week, month or year."""
        d = date.fromisoformat(self._chart_anchor or self._now())
        if self._chart_kind == "week":
            d = date.fromordinal(d.toordinal() + 7 * delta)
        elif self._chart_kind == "month":
            d = date.fromisoformat(_shift_month(d.isoformat()[:7], delta) + "-01")
        else:
            d = date(d.year + delta, 1, 1)
        self._chart_anchor = d.isoformat()
        self._reload_chart()

    @Slot()
    def chartToday(self):
        self._chart_anchor = ""
        self._reload_chart()

    @Slot(str)
    def setChartCampaign(self, name):
        self._chart_campaign = name or ""
        self._reload_chart()

    @Slot(str, result="QVariantList")
    def usedSenders(self, search):
        """Sender accounts the automation has used (any recorded activity), newest activity first."""
        needle = search.strip().lower()
        rows = [dict(s, label=STATE_LABELS.get(s["status"], s["status"])) for s in self._snapshot["senders"]
                if s["last_activity"] and (not needle or needle in s["email"].lower())]
        return sorted(rows, key=lambda s: s["last_activity"], reverse=True)

    @Slot(str, str, result="QVariantList")
    def problemRows(self, category, search):
        """Blocked / limit reached / other problem senders; category 'all' or one PROBLEMS key."""
        kinds = list(workspace_snapshot.PROBLEMS) if category == "all" else [category]
        if not set(kinds) <= set(workspace_snapshot.PROBLEMS):
            return []
        return [dict(s, label=STATE_LABELS.get(s["status"], s["status"]))
                for k in kinds for s in workspace_snapshot.problem_list(self._snapshot, k, search)]

    @Slot(bool, result=str)
    def saveSenderReport(self, to_printer):
        """Capture the signed-in campaign's sheet with the passwords hidden, then print it or open its folder."""
        from mail_engine.sender.sender_manager import SENDER_REPORT_PATH, SenderManager
        root = self._root_provider()
        if not root or not self._report_unlocked():
            return "Confirm your account password first."
        if not self._engine_idle():
            return "Wait until the automation run ends to generate this report."
        paths = campaign_paths(root)
        campaign = paths.get(self._chart_campaign)
        if campaign is None:
            if len(paths) != 1:
                return "Select a campaign in Edit Report first." if paths else "No campaign is available."
            campaign = next(iter(paths.values()))
        try:
            source = sender_admin.list_path(campaign)
        except sender_admin.SenderAdminError as exc:
            return str(exc)

        destination = Path(root) / SENDER_REPORT_PATH
        try:
            with TemporaryDirectory(prefix="sender-report-") as folder:
                SenderManager.capture_sender_sheet(sender_admin.masked_copy(source, folder), destination)
        except ImportError:
            return "The Excel screenshot components are missing from this installation."
        except OSError:
            return "Could not read the sender list or save to the workspace Report folder."
        except Exception:
            return "Could not capture the sender list. Check that Microsoft Excel is installed and opens the file."

        try:
            if to_printer:
                os.startfile(str(destination), "print")  # noqa: S606 local image this app just wrote
                return f"Handed the image to Windows for printing. Saved to {destination}."
            os.startfile(str(destination.parent))  # noqa: S606
        except (OSError, AttributeError):
            action = "print the image" if to_printer else "open the folder"
            return f"Saved to {destination}. Windows could not {action}."
        return f"Saved to {destination}."

    @Slot()
    def refresh(self):
        root = self._root_provider()
        self._campaigns = reports.campaign_databases(root) if root else []
        names = [n for n, _ in self._campaigns]
        if self._value == self._seen_day[:len(self._value)]:       # was showing today: move on after midnight
            self._value = self._now()[:len(self._value)]
        self._seen_day = self._now()
        if self._campaign not in names:
            self._campaign = names[0] if names else ""
        self._load()

    @Slot(str)
    def setCampaign(self, name):
        self._campaign = name
        self._load()

    @Slot(str)
    def setKind(self, kind):
        if kind not in ("day", "month") or kind == self._kind:
            return
        self._kind = kind
        self._value = self._now() if kind == "day" else self._now()[:7]
        self._load()

    @Slot(int)
    def shift(self, delta):
        if self._kind == "day":
            self._value = date.fromordinal(date.fromisoformat(self._value).toordinal() + delta).isoformat()
        else:
            self._value = _shift_month(self._value, delta)
        self._load()

    def _load(self):
        db = dict(self._campaigns).get(self._campaign)
        self._rows, self._series, self._activity = [], [], []
        self._summary = reports.totals([])
        if db is None:
            self._message = ("No campaign has run yet, so there is nothing to report. Test-mode runs are "
                             "simulated and never appear in reports.")
            self.changed.emit()
            return
        try:
            raw = reports.sender_report(db, (self._kind, self._value), self._today)
            self._summary = reports.totals(raw)
            self._rows = [dict(r, state_label=STATE_LABELS[r["state"]],
                               failures=r["login_failures"] + r["session_failures"]) for r in raw]
            self._series = reports.series(db, "month", self._value[:7]) if self._kind == "month" else []
            self._activity = reports.recent_activity(db, 15)
            self._message = ""
        except sqlite3.Error as exc:
            self._message = f"The campaign database could not be read ({exc}). Try again in a moment."
        self.changed.emit()
