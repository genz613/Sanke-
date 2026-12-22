"""QML bridge for the Recipients page: list validation, import preview, confirmed import."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PySide6.QtCore import Property, QObject, QTimer, QUrl, Signal, Slot

from desktop import recipient_admin as ra
from desktop.list_campaign import ListCampaign
from desktop.recipient_browser import RecipientIndex


def _browse(folder):
    path = ra.list_path(folder)
    headers, rows, col = ra._read(path)
    numbers, addresses = [], []
    for number, row in enumerate(rows, 2 if headers is not None else 1):
        if col < len(row) and row[col] is not None and str(row[col]).strip():
            numbers.append(number)
            addresses.append(row[col])
    del rows
    excluded = ra._excluded(folder)
    index = RecipientIndex(addresses, excluded, row_numbers=numbers)
    totals = index.totals
    held = sum(e.lower() in excluded for i, e in enumerate(index.emails)
               if index.category[i] not in ("duplicate", "malformed", "too_long"))
    summary = dict(file=path.name, rows=totals["total"], valid=totals["unique"],
                   invalid=totals["invalid"], duplicates=totals["duplicate"],
                   excluded=held, available=totals["unique"] - held)
    domains = [{"label": "All domains", "domain": ""}]
    domains.extend({**d, "label": f"{d['domain']} ({d['count']})"}
                   for d in index.domain_counts())
    return index, summary, domains


class RecipientsBridge(QObject):
    changed = Signal()

    def __init__(self, root_provider, parent=None, selection=None, background=False):
        super().__init__(parent)
        self._selection = selection or ListCampaign(root_provider)
        self._selection.changed.connect(self._reset)
        self._pool = ThreadPoolExecutor(max_workers=1) if background else None
        self._timer = QTimer(self)
        self._timer.setInterval(40)
        self._timer.timeout.connect(self._finish)
        self._future = None
        self._reset()

    browserChanged = Signal()
    resetFilters = Signal()

    def _reset(self):
        self._timer.stop()
        if self._future is not None:
            self._future.cancel()
        self._future = self._index = None
        self._summary, self._pending, self._source = {}, {}, None
        self._message, self._error = "", False
        self._domains, self._page = [], {}
        self.resetFilters.emit()
        self.browserChanged.emit()
        self.changed.emit()

    @Property("QVariantList", notify=changed)
    def domains(self):
        return self._domains

    @Property("QVariantList", notify=changed)
    def domainSummary(self):
        return self._domains[1:]

    @Property(bool, notify=changed)
    def busy(self):
        return self._future is not None

    @Property("QVariantMap", notify=browserChanged)
    def listing(self):
        return self._page

    @Slot(str, str, str, int)
    def browse(self, category, domain, search, page):
        if self._index is not None:
            self._page = self._index.query(category, domain, search, page)
            for row in self._page["rows"]:
                if row["status"] == "eligible":
                    row["category"] = "Format checked"
            self.browserChanged.emit()

    @Property("QVariantList", notify=changed)
    def campaigns(self):
        return self._selection.names

    @Property(str, notify=changed)
    def campaign(self):
        return self._selection.name

    @Property("QVariantMap", notify=changed)
    def summary(self):
        return self._summary

    @Property("QVariantMap", notify=changed)
    def pending(self):
        # Counts and the problem sample only; the list of new addresses stays on this side.
        return {k: v for k, v in self._pending.items() if k != "new"}

    @Property(str, notify=changed)
    def message(self):
        return self._message

    @Property(bool, notify=changed)
    def messageIsError(self):
        return self._error

    def _note(self, text, error):
        self._message, self._error = text, error
        self.changed.emit()

    def _dir(self):
        return self._selection.folder()

    @Slot()
    def refresh(self):
        self._selection.refresh()
        self._reset()
        self._load()

    def _load(self):
        folder = self._dir()
        if folder is None:
            self._note("No campaign has a recipient list yet.", True)
            return
        self._folder = folder
        if self._pool:
            self._future = self._pool.submit(_browse, folder)
            self._timer.start()
            self.changed.emit()
        else:
            self._finish()

    def _finish(self):
        if self._future and not self._future.done():
            return
        self._timer.stop()
        future, self._future = self._future, None
        if self._dir() != self._folder:
            self._reset()
            return
        try:
            self._index, self._summary, self._domains = future.result() if future else _browse(self._folder)
        except ra.RecipientAdminError:
            self._note("Check that the campaign has a recipient list with an Email column.", True)
            return
        except Exception:
            # File parsers can include raw cell contents in exception messages.
            self._note("Cannot read the recipient list or history. Check the file and Email column.", True)
            return
        self.browse("all", "", "", 0)
        self.changed.emit()

    @Slot(str)
    def setCampaign(self, name):
        if self._selection.select(name):
            self._reset()
            self._load()

    @Slot("QVariant", result=bool)
    def preview(self, url):
        return self._preview(url, replace=False)

    @Slot("QVariant", result=bool)
    def previewReplacement(self, url):
        return self._preview(url, replace=True)

    def _preview(self, url, *, replace):
        url = url if isinstance(url, QUrl) else QUrl(str(url))
        path = Path(url.toLocalFile() if url.isLocalFile() else str(url))
        folder = self._dir()
        self._pending, self._source = {}, None
        if folder is None:
            return False
        try:
            self._pending, self._source = ra.preview_import(folder, path, replace=replace), path
        except Exception:
            self._note("Cannot preview this file. Check the recipient list and Email column.", True)
            return False
        self._note("", False)
        return True

    @Slot()
    def cancelImport(self):
        self._pending, self._source = {}, None
        self.changed.emit()

    @Slot(result=bool)
    def confirmImport(self):
        folder = self._dir()
        if folder is None or self._source is None:
            self._note("Choose a file to import first.", True)
            return False
        replacing = self._pending.get("replace", False)
        try:
            if replacing:
                done = ra.apply_replacement(folder, self._source, expected=self._pending)
            else:
                done = ra.apply_import(folder, self._source)   # recomputed under the engine's lock
        except (ra.RecipientAdminError, PermissionError) as exc:
            self._note(str(exc), True)
            return False
        except OSError as exc:
            self._note(f"The recipient list could not be changed: {exc}", True)
            return False
        except Exception:
            self._note("The recipient file could not be processed. Check the file and try again.", True)
            return False
        filename = self._summary.get("file", "the list")
        self._reset()
        skipped = done["already_in_list"] + done["invalid"] + done["duplicates"] + done["excluded"]
        if replacing:
            self._message = (f"Recipient list replaced with {done['added']} address(es); {skipped} row(s) skipped. "
                             "A backup of the previous list is in the backups folder.")
        else:
            self._message = (f"Added {done['added']} recipient(s) to {filename}; "
                             f"{skipped} row(s) skipped. A backup of the previous list is in the backups folder."
                             if done["added"] else "Nothing new to add; the list was not changed.")
        self._error = False
        self._load()
        return True
