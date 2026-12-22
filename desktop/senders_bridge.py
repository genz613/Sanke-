"""QML bridge for the Senders page: list, search, filter, add, edit, remove, pause and resume."""

import sqlite3
from zipfile import BadZipFile

from PySide6.QtCore import Property, QObject, Signal, Slot

from desktop.list_campaign import ListCampaign
from desktop import sender_admin as sa
from desktop.reports_bridge import STATE_LABELS

LABELS = dict(STATE_LABELS, new="New (not run yet)")
FILTERS = ["all", "ready", "new", "completed", "limit_reached", "blocked", "need_verification", "failed",
           "paused", "removed"]


class SendersBridge(QObject):
    changed = Signal()
    selectionChanged = Signal()

    def __init__(self, root_provider, parent=None, today=None, engine_idle=lambda: True, selection=None):
        super().__init__(parent)
        self._selection = selection or ListCampaign(root_provider)
        self._selection.changed.connect(self._clear_selection)
        self._engine_idle = engine_idle                    # the engine's config is global: import only when idle
        self._today = today
        self._file = ""
        self._all, self._search, self._filter = [], "", "all"
        self._message, self._error = "", False

    # ------------------------------------------------------------- properties
    @Property("QVariantList", notify=changed)
    def campaigns(self):
        return self._selection.names

    @Property(str, notify=changed)
    def campaign(self):
        return self._selection.name

    @Property("QVariantList", constant=True)
    def filters(self):
        return [{"key": k, "label": "All states" if k == "all" else LABELS[k]} for k in FILTERS]

    @Property(str, notify=changed)
    def filter(self):
        return self._filter

    @Property("QVariantList", notify=changed)
    def rows(self):
        text = self._search.strip().lower()
        return [r for r in self._all
                if (self._filter == "all" or r["state"] == self._filter) and text in r["email"].lower()]

    @Property("QVariantMap", notify=changed)
    def counts(self):
        out = {k: 0 for k in FILTERS}
        out["all"] = len(self._all)
        for r in self._all:
            out[r["state"]] += 1
        return out

    @Property(str, notify=changed)
    def message(self):
        return self._message

    @Property(bool, notify=changed)
    def messageIsError(self):
        return self._error

    # ------------------------------------------------------------------ slots
    def _dir(self):
        return self._selection.folder()

    @Slot()
    def refresh(self):
        self._selection.refresh()
        self._reset()
        self._load()

    @Property(str, notify=changed)
    def fileName(self):
        return self._file

    def _clear_selection(self):
        self._search, self._filter = "", "all"
        self._reset()
        self.selectionChanged.emit()

    def _reset(self):
        self._all, self._file, self._message, self._error = [], "", "", False
        self.changed.emit()

    def _load(self):
        self._all = []
        folder = self._dir()
        if folder is None:
            self._note("No campaign has a sender list yet.", True)
            return
        try:
            self._file = sa.list_path(folder).name
            self._all = [dict(r, state_label=LABELS[r["state"]], status=r["state"]) for r in sa.list_senders(folder, self._today)]
        except sa.SenderAdminError as exc:
            self._file = ""
            self._note(str(exc), True)
            return
        except (OSError, sqlite3.Error, ValueError, KeyError, BadZipFile):
            self._file = ""
            self._note("Cannot read the selected sender list or history.", True)
            return
        self.changed.emit()

    def _note(self, text, error=False):
        self._message, self._error = text, error
        self.changed.emit()

    def _do(self, work, done):
        folder = self._dir()
        if folder is None:
            return False
        try:
            result = work(folder)
        except (sa.SenderAdminError, PermissionError) as exc:
            self._note(str(exc), True)
            return False
        except OSError as exc:
            self._note(f"The sender list could not be changed: {exc}", True)
            return False
        self._message, self._error = (done(result) if callable(done) else done), False
        self._load()
        return True

    @Slot(str)
    def setCampaign(self, name):
        if self._selection.select(name):
            self._reset()
            self._load()

    @Slot(str)
    def setSearch(self, text):
        self._search = text
        self.changed.emit()

    @Slot(str)
    def setFilter(self, key):
        if key in FILTERS:
            self._filter = key
            self.changed.emit()

    @Slot(str, str, result=bool)
    def add(self, email, password):
        return self._do(lambda f: sa.add_sender(f, email, password),
                        f"Added {email.strip()}. It joins the next run.")

    @Slot(str, str, str, result=bool)
    def edit(self, email, new_email, new_password):
        return self._do(lambda f: sa.edit_sender(f, email, new_email, new_password), "Saved.")

    @Slot(str, result=bool)
    def remove(self, email):
        return self._do(lambda f: sa.remove_sender(f, email),
                        f"Removed {email} from the list. Its history is kept.")

    @Slot(str, result=bool)
    def pause(self, email):
        return self._do(lambda f: sa.set_paused(f, email, True, prepare=self._prepare),
                        lambda changed: f"Paused {email}." if changed else f"{email} was already paused.")

    def _prepare(self, folder):
        if not self._engine_idle():
            raise sa.SenderAdminError("Stop the automation first: a sender that has never run is imported "
                                      "before it can be paused.")
        sa.import_campaign(folder)

    @Slot(str, result=bool)
    def resume(self, email):
        return self._do(lambda f: sa.set_paused(f, email, False),
                        lambda changed: f"Resumed {email}." if changed else f"{email} was not paused.")

    @Slot(result="QVariantMap")
    def recordedResults(self):
        folder = self._dir()
        if folder is None:
            return {}
        try:
            return sa.recorded_results(folder)
        except (OSError, ValueError, KeyError, BadZipFile):
            self._note("Cannot read the selected sender report.", True)
            return {}
