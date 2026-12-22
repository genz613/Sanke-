"""Isolated Sender Report prototype on generated sender001@example.test-style data.
Not connected to the engine or any workspace. Run: python -m desktop.sender_report_prototype"""

import os
import random
import sys
from datetime import date, timedelta

os.environ.setdefault("QT_QUICK_CONTROLS_STYLE", "Basic")

from PySide6.QtCore import Property, QObject, QUrl, Signal, Slot
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlApplicationEngine

from desktop import sender_report
from desktop.common import QML_DIR, force_light


def synthetic_campaigns(seed=11):
    """{campaign: records}. Groups of six senders; some days unrecorded; one group with no history at all."""
    rnd = random.Random(seed)
    out, n = {}, 0
    for name, senders, days in (("Synthetic A", 26, 8), ("Synthetic B", 18, 5), ("Synthetic C", 12, 3)):
        start = date(2026, 12, 20) - timedelta(days=days - 1)
        records = []
        for i in range(senders):
            n += 1
            group = i // 6 + 1
            results = {}
            if not (name == "Synthetic A" and group == 5):            # this group never recorded anything
                for d in range(days):
                    if rnd.random() < 0.15:
                        continue                                      # nothing recorded that day
                    results[(start + timedelta(days=d)).isoformat()] = rnd.choices(
                        ["NEED_VERIFICATION", "FAILED", "BLOCKED", "LIMIT_REACHED", str(rnd.randint(0, 40))],
                        weights=[30, 10, 8, 8, 44])[0]
            records.append({"email": f"sender{n:03d}@example.test",
                            "group": group, "results": results})
        out[name] = records
    return out


class SenderReportBridge(QObject):
    changed = Signal()

    def __init__(self, campaigns, parent=None):
        super().__init__(parent)
        self._campaigns = campaigns
        self._q = {"campaign": next(iter(campaigns), ""), "date_from": "", "date_to": "",
                   "search": "", "status": "all", "sort": "email"}
        self._message = ""
        self._rebuild()

    def _rebuild(self):
        q = self._q
        self._report = sender_report.build(self._campaigns.get(q["campaign"], []), q["date_from"], q["date_to"],
                                           q["search"], q["status"], q["sort"])
        self.changed.emit()

    @Property("QVariantList", notify=changed)
    def campaigns(self): return list(self._campaigns)
    @Property(str, notify=changed)
    def campaign(self): return self._q["campaign"]
    @Property("QVariantList", notify=changed)
    def allDates(self):
        return sorted({d for r in self._campaigns.get(self._q["campaign"], []) for d in r["results"]})
    @Property(str, notify=changed)
    def dateFrom(self): return self._q["date_from"]
    @Property(str, notify=changed)
    def dateTo(self): return self._q["date_to"]
    @Property(str, notify=changed)
    def status(self): return self._q["status"]
    @Property("QVariantMap", notify=changed)
    def summary(self): return self._report["summary"]
    @Property("QVariantList", notify=changed)
    def dates(self): return self._report["dates"]
    @Property("QVariantList", notify=changed)
    def columns(self):
        cols = [{"title": "Email", "key": "email", "width": 0},
                {"title": "Latest", "key": "status", "width": 120}]
        return cols + [{"title": d[8:10] + "-" + d[5:7], "key": f"d{i}", "width": 150}
                       for i, d in enumerate(self._report["dates"])]
    @Property("QVariantList", notify=changed)
    def rows(self):
        return [{"email": r["email"], "status": r["status"],
                 **{f"d{i}": (v or "—") for i, v in enumerate(r["values"])}} for r in self._report["rows"]]
    @Property(str, notify=changed)
    def message(self): return self._message
    @Slot(str)
    def setCampaign(self, c): self._q.update(campaign=c, date_from="", date_to=""); self._rebuild()
    @Slot(str, str)
    def setRange(self, a, b): self._q.update(date_from=a, date_to=b); self._rebuild()
    @Slot(str)
    def setSearch(self, s): self._q["search"] = s; self._rebuild()
    @Slot(str)
    def setStatus(self, s): self._q["status"] = s; self._rebuild()
    @Slot(str)
    def setSort(self, s): self._q["sort"] = s; self._rebuild()

    @Slot("QVariant")
    def export(self, url):
        path = QUrl(url).toLocalFile() if not isinstance(url, str) or url.startswith("file:") else url
        try:
            n = sender_report.export_csv(self._report, path)
            self._message = f"Exported {n} sender(s) to {path}. No passwords are included."
        except OSError as exc:
            self._message = f"Export failed: {exc}"
        self.changed.emit()


def create_engine(bridge):
    engine = QQmlApplicationEngine()
    engine.warnings.connect(lambda ws: [print("QML:", w.toString(), file=sys.__stderr__) for w in ws])
    engine.rootContext().setContextProperty("report", bridge)
    engine.load(QUrl.fromLocalFile(str(QML_DIR / "SenderReportPrototype.qml")))
    return engine


def main(argv=None):
    app = QGuiApplication(argv or sys.argv)
    force_light(app)
    bridge = SenderReportBridge(synthetic_campaigns())
    engine = create_engine(bridge)
    if not engine.rootObjects():
        return 1
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
