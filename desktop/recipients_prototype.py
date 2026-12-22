"""Isolated Recipients page prototype. Generated example.test data or a file the user picks; the picked file is only
read. Not connected to the engine, any workspace or any sending. Run: python -m desktop.recipients_prototype [rows]"""

import os
import queue
import random
import sys
import threading
from pathlib import Path

os.environ.setdefault("QT_QUICK_CONTROLS_STYLE", "Basic")

from PySide6.QtCore import Property, QObject, QUrl, Signal, Slot
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlApplicationEngine

from desktop import recipient_files
from desktop.common import QML_DIR, force_light
from desktop.recipient_browser import RecipientIndex

DOMAINS = ["mail-a.example.test", "mail-b.example.test", "shop.example.test", "news.example.test", "club.example.test"]
TYPO_DOMAINS = ["mial-a.example.test", "mail-a.exmaple.test", "shop.example.tset", "club.exmple.test"]
DEFAULT_SUPPRESSION = Path.home() / "OutlookAutomationLocal" / "recipients-prototype" / "suppression.csv"


def synthetic_list(n, seed=7):
    """n rows on example.test domains: mostly people, plus malformed, too long, role, typo and repeated rows."""
    rnd = random.Random(seed)
    emails = []
    for i in range(n):
        r = rnd.random()
        if r < 0.03:
            emails.append(rnd.choice([f"broken{i}example.test", f"user{i}@", f"@{DOMAINS[0]}", f"user {i}@{DOMAINS[1]}",
                                      f"user..{i}@{DOMAINS[2]}", f"user{i}@{DOMAINS[3]}@x.example.test"]))
        elif r < 0.035:
            emails.append(rnd.choice([f"{'x' * 70}{i}@{DOMAINS[0]}", f"u{i}@{'d' * 70}.example.test"]))
        elif r < 0.045:
            emails.append(f"{rnd.choice(['info', 'support', 'noreply', 'sales', 'admin'])}@org{i % 400}.example.test")
        elif r < 0.05:
            emails.append(f"person{i:06d}@{rnd.choice(TYPO_DOMAINS)}")
        elif r < 0.10 and emails:
            emails.append(rnd.choice(emails).upper() if rnd.random() < 0.3 else rnd.choice(emails))
        else:
            emails.append(f"person{i:06d}@{rnd.choices(DOMAINS, weights=[40, 25, 15, 12, 8])[0]}")
    excluded = [e for e in emails[: n // 2] if rnd.random() < 0.1]
    return emails, excluded


def write_synthetic_files(folder, n, seed=7, xlsx=True):
    """recipients-<n>.csv (and .xlsx) in folder from synthetic_list; returns the paths."""
    from openpyxl import Workbook
    folder = Path(folder)
    emails, _ = synthetic_list(n, seed)
    csv_path = folder / f"recipients-{n}.csv"
    with open(csv_path, "w", encoding="utf-8", newline="") as f:
        f.write("Name,Email\n")
        f.writelines(f"Person {i},{e.replace(',', ' ')}\n" for i, e in enumerate(emails))
    paths = [csv_path]
    if xlsx:
        wb = Workbook(write_only=True)
        ws = wb.create_sheet()
        ws.append(["Name", "Email"])
        for i, e in enumerate(emails):
            ws.append([f"Person {i}", e])
        wb.save(folder / f"recipients-{n}.xlsx")
        paths.append(folder / f"recipients-{n}.xlsx")
    return paths


def _local(url):
    if isinstance(url, QUrl):
        return url.toLocalFile()
    url = str(url)
    return QUrl(url).toLocalFile() if url.startswith("file:") else url


class RecipientBrowserBridge(QObject):
    changed = Signal()
    _wake = Signal()                      # payload-free; results come back through a thread-safe queue

    def __init__(self, loader, page_size=100, suppression_path=DEFAULT_SUPPRESSION, parent=None):
        super().__init__(parent)
        self._page_size, self._supp_path = page_size, Path(suppression_path)
        self._index, self._emails, self._excluded = None, [], []
        self._q = {"filter": "all", "domain": "", "search": "", "page": 0}
        self._page = {"rows": [], "matches": 0, "page": 0, "pages": 1}
        self._source = {"file": "Generated example.test data", "path": "", "format": "generated", "encoding": "—"}
        self._message, self._pending = "", 0
        try:
            self._suppressed = recipient_files.load_suppression(self._supp_path)
        except recipient_files.RecipientFileError as exc:
            self._suppressed, self._message = set(), str(exc)
        self._jobs, self._results = queue.SimpleQueue(), queue.SimpleQueue()
        self._wake.connect(self._drain)
        threading.Thread(target=self._worker, daemon=True).start()    # one worker: jobs finish in order
        self._submit(lambda: self._load(loader))

    # ---------------------------------------------------------------- background work
    def _worker(self):
        while True:
            fn = self._jobs.get()
            try:
                result = fn()
            except (recipient_files.RecipientFileError, OSError, ValueError) as exc:
                result = {"message": str(exc)}
            self._results.put(result)
            self._wake.emit()

    def _submit(self, fn):
        self._pending += 1
        self.changed.emit()
        self._jobs.put(fn)

    def _drain(self):
        while True:
            try:
                result = self._results.get_nowait()
            except queue.Empty:
                break
            self._pending -= 1
            for key in ("index", "page", "source", "message"):
                if key in result:
                    setattr(self, "_" + key, result[key])
        self.changed.emit()

    def _load(self, loader, source=None):
        emails, excluded = loader()
        self._emails, self._excluded = emails, excluded
        return self._rebuild(source=source)

    def _rebuild(self, source=None, message=None):
        index = RecipientIndex(self._emails, self._excluded, self._suppressed)
        out = {"index": index, "page": index.query(page_size=self._page_size, **self._q)}
        if source is not None:
            out["source"] = source
        if message is not None:
            out["message"] = message
        return out

    def _requery(self):
        index, q = self._index, dict(self._q)
        if index is not None:
            self._submit(lambda: {"page": index.query(page_size=self._page_size, **q)})

    # ---------------------------------------------------------------- properties
    @Property(bool, notify=changed)
    def busy(self): return self._pending > 0
    @Property("QVariantMap", notify=changed)
    def totals(self): return self._index.totals if self._index else {}
    @Property("QVariantList", notify=changed)
    def domains(self): return self._index.domain_counts() if self._index else []
    @Property("QVariantList", notify=changed)
    def rows(self): return self._page["rows"]
    @Property(int, notify=changed)
    def matches(self): return self._page["matches"]
    @Property(int, notify=changed)
    def page(self): return self._page["page"]
    @Property(int, notify=changed)
    def pages(self): return self._page["pages"]
    @Property(str, notify=changed)
    def filter(self): return self._q["filter"]
    @Property(str, notify=changed)
    def domain(self): return self._q["domain"]
    @Property("QVariantMap", notify=changed)
    def source(self): return self._source
    @Property(str, notify=changed)
    def message(self): return self._message
    @Property(str, notify=changed)
    def suppressionPath(self): return str(self._supp_path)

    # ---------------------------------------------------------------- browsing
    @Slot(str)
    def setFilter(self, f): self._q.update(filter=f, page=0); self._requery()
    @Slot(str)
    def setDomain(self, d): self._q.update(domain="" if d == self._q["domain"] else d, page=0); self._requery()
    @Slot(str)
    def setSearch(self, s): self._q.update(search=s, page=0); self._requery()
    @Slot(int)
    def goToPage(self, p): self._q["page"] = p; self._requery()

    # ---------------------------------------------------------------- files
    @Slot("QVariant")
    def importFile(self, url):
        path = _local(url)

        self._q.update(domain="", page=0)

        def job():
            emails, info = recipient_files.read_recipients(path)
            src = {**info, "path": path}
            out = self._load(lambda: (emails, []), source=src)
            out["message"] = (f"Imported {info['rows']:,} rows from {info['file']} (column {info['column']}, "
                              f"{info['encoding']}). The file itself was not changed.")
            return out
        self._submit(job)

    @Slot("QVariant")
    def exportTo(self, url):
        folder, index, source = _local(url), self._index, self._source.get("path") or None

        def job():
            counts = recipient_files.export_lists(index, folder, source)
            parts = ", ".join(f"{n:,} {name.removeprefix('recipients-').removesuffix('.csv')}" for name, n in counts.items())
            return {"message": f"Exported to {folder}: {parts}. Suppressed addresses are never in the eligible file."}
        if index is not None:
            self._submit(job)

    def _change_suppression(self, update, note):
        def job():
            update(self._suppressed)
            recipient_files.save_suppression(self._supp_path, self._suppressed)
            return self._rebuild(message=note())
        self._submit(job)

    @Slot(str)
    def suppress(self, email):
        key = email.strip().lower()
        self._change_suppression(lambda s: s.add(key), lambda: f"{key} added to the suppression list.")

    @Slot(str)
    def unsuppress(self, email):
        key = email.strip().lower()
        self._change_suppression(lambda s: s.discard(key), lambda: f"{key} removed from the suppression list.")

    @Slot("QVariant")
    def addSuppressionFile(self, url):
        path = _local(url)
        added = []

        def update(s):
            emails, _ = recipient_files.read_recipients(path)
            new = {e.strip().lower() for e in emails if e.strip()} - s
            added.append(len(new))
            s |= new
        self._change_suppression(update, lambda: f"{added[0]:,} new address(es) added to the suppression list from "
                                                 f"{Path(path).name}. That file was not changed.")


def create_engine(bridge):
    engine = QQmlApplicationEngine()
    engine.warnings.connect(lambda ws: [print("QML:", w.toString(), file=sys.__stderr__) for w in ws])
    engine.rootContext().setContextProperty("browser", bridge)
    engine.load(QUrl.fromLocalFile(str(QML_DIR / "RecipientsPrototype.qml")))
    return engine


def main(argv=None):
    argv = argv or sys.argv
    n = int(argv[1]) if len(argv) > 1 else 120_000
    app = QGuiApplication(argv)
    force_light(app)
    bridge = RecipientBrowserBridge(lambda: synthetic_list(n))
    engine = create_engine(bridge)
    if not engine.rootObjects():
        return 1
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
