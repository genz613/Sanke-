"""Edit the engine's folder schedule without rewriting unrelated YAML settings."""

import os
import re
import tempfile
from pathlib import Path

import yaml
from mail_engine.config import DEFAULT_RECIPIENT_CAP, schedule_folder_key, schedule_limits
from PySide6.QtCore import Property, QLockFile, QObject, Signal, Slot

DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def schedule_key(name):
    """The engine's schedule for an account name, or "" when there is none.

    The engine matches name prefixes, so "Devika" would get the "dev" schedule. Only a whole first word counts here.
    """
    words = " ".join(name.lower().split())
    return schedule_folder_key(name) if "jgm73" in words or re.match(r"(grow ?more|bingo|dhruv|dev)\b", words) else ""


def schedule_problem(name, day):
    """Why a live run must not start for this account today, or "". Without a schedule the engine has no daily cap."""
    from mail_engine import config as engine
    limits = engine.FOLDERS_CONFIG.get(schedule_key(name), {}).get(day) if schedule_key(name) else None
    if not limits:
        return f"no sending schedule is set for '{name}' on {day}."
    return "" if limits.get("recipient_cap") else f"the {day} schedule has no daily recipient cap."


def _range(values):
    if not isinstance(values, list) or len(values) != 2 or any(type(n) is not int or n < 1 for n in values):
        raise ValueError("Limits must be positive whole numbers.")
    if any(n > 2147483647 for n in values):
        raise ValueError("Limits must be at most 2,147,483,647.")
    if values[0] > values[1]:
        raise ValueError("Minimum must not exceed maximum.")
    return values


def _check_cap(cap, bcc_max):
    if type(cap) is not int or not 1 <= cap <= 2147483647:
        raise ValueError("The recipient cap must be a positive whole number up to 2,147,483,647.")
    if bcc_max > cap:
        raise ValueError("Maximum BCC cannot exceed the daily recipient cap.")


def _read(text):
    data = yaml.safe_load(text)
    if not isinstance(data, dict) or not isinstance(data.get("folders"), dict):
        raise ValueError("The schedule must contain a folders mapping.")
    for folder, days in data["folders"].items():
        if not isinstance(folder, str) or not isinstance(days, dict):
            raise ValueError("Invalid folder schedule.")
        for day, limits in days.items():
            if day not in DAYS or not isinstance(limits, dict):
                raise ValueError(f"Invalid day in {folder}.")
            for key in ("emails", "bcc"):
                _range(limits.get(key))
            if "recipient_cap" in limits:
                _check_cap(limits["recipient_cap"], limits["bcc"][1])
    return data


def _node(mapping, key):
    matches = [value for name, value in mapping.value if name.value == key]
    if len(matches) != 1:
        raise ValueError(f"Expected one {key} entry in the schedule.")
    return matches[0]


def _edit(text, folder, day, emails, bcc, cap):
    """Update one schedule row while retaining formatting and comments."""
    original = _read(text)
    entry = _node(_node(_node(yaml.compose(text), "folders"), folder), day)
    replacements = []
    for key, values in (("emails", emails), ("bcc", bcc)):
        for node, value in zip(_node(entry, key).value, values):
            replacements.append((node.start_mark.index, node.end_mark.index, str(value)))

    previous = original["folders"][folder][day]
    if "recipient_cap" in previous:
        node = _node(entry, "recipient_cap")
        replacements.append((node.start_mark.index, node.end_mark.index, str(cap)))
    else:
        first = entry.value[0][0].start_mark
        separator = ", " if entry.flow_style else ("\r\n" if "\r\n" in text else "\n") + " " * first.column
        replacements.append((first.index, first.index, f"recipient_cap: {cap}{separator}"))

    # The shipped flow-style schedule annotates rows with the reported recipient range.
    if entry.flow_style:
        end = entry.end_mark.index
        old_report = [n * previous["bcc"][1] for n in previous["emails"]]
        comment = re.match(rf"[ \t]+#[ \t]*{old_report[0]}-{old_report[1]}(?=\s|$)", text[end:])
        if comment:
            start = end + comment.group().index(str(old_report[0]))
            replacements.append((start, end + comment.end(), f"{emails[0] * bcc[1]}-{emails[1] * bcc[1]}"))

    result = text
    for start, end, value in sorted(replacements, reverse=True):
        result = result[:start] + value + result[end:]
    expected = dict(original)
    expected["folders"] = dict(original["folders"])
    expected["folders"][folder] = dict(original["folders"][folder])
    expected["folders"][folder][day] = dict(previous, emails=emails, bcc=bcc, recipient_cap=cap)
    if _read(result) != expected:
        raise ValueError("This schedule uses shared YAML values. Edit the file directly and reload.")
    return result, expected["folders"]


def _replace(path, original, updated):
    lock = QLockFile(str(path) + ".lock")
    if not lock.tryLock(0):
        raise ValueError("Cannot lock the schedule file. Check that its folder is writable and try again.")
    temp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
            temp = Path(handle.name)
            handle.write(updated.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        if path.read_bytes().decode("utf-8") != original:
            raise ValueError("Schedule changed on disk. Reload before saving.")
        os.replace(temp, path)
    finally:
        lock.unlock()
        if temp is not None:
            temp.unlink(missing_ok=True)


class SchedulesBridge(QObject):
    changed = Signal()
    rowsChanged = Signal()
    selectionChanged = Signal()

    def __init__(self, path, authorized, idle, folder_provider, on_saved=None, parent=None):
        super().__init__(parent)
        self._path = Path(path)
        self._authorized = authorized
        self._idle = idle
        self._folder_provider = folder_provider
        self._on_saved = on_saved
        self._days = {}
        self._source = ""
        self._folder = self._day = ""
        self._message = ""
        self._error = False

    @Property(str, notify=rowsChanged)
    def folder(self):
        return self._folder

    @Property("QVariantList", notify=rowsChanged)
    def rows(self):
        rows = []
        for day in DAYS:
            if day in self._days:
                limits = schedule_limits(self._days[day])
                rows.append({"day": day, "emails": str(limits["emails"][1]),
                             "bcc": " – ".join(map(str, limits["bcc"])), "recipient_cap": limits["recipient_cap"]})
        return rows

    @Property("QVariantMap", notify=selectionChanged)
    def selected(self):
        if not self._day:
            return {}
        limits = self._days[self._day]
        return dict(limits, day=self._day, recipient_cap=limits.get("recipient_cap", DEFAULT_RECIPIENT_CAP))

    @Property(str, notify=changed)
    def message(self):
        return self._message

    @Property(bool, notify=changed)
    def messageIsError(self):
        return self._error

    def _note(self, message="", error=False):
        self._message, self._error = message, error
        self.changed.emit()

    @Slot()
    def clear(self):
        self._days, self._source = {}, ""
        self._folder = self._day = ""
        self.rowsChanged.emit()
        self._note()
        self.selectionChanged.emit()

    @Slot()
    def refresh(self):
        self.clear()
        if not self._authorized():
            return
        folder = self._folder_provider()
        if not folder:
            return
        try:
            self._source = self._path.read_bytes().decode("utf-8")
            self._days = _read(self._source)["folders"].get(folder, {})
            self._folder = folder
            self.rowsChanged.emit()
        except (OSError, ValueError, yaml.YAMLError) as exc:
            self._note(f"Cannot load schedule: {exc}", True)

    def _has_access(self):
        return self._authorized() and self._folder and self._folder == self._folder_provider()

    @Slot(str, result=bool)
    def select(self, day):
        if not self._has_access() or not self._idle() or day not in self._days:
            return False
        self._day = day
        self._note()
        self.selectionChanged.emit()
        return True

    @Slot()
    def cancel(self):
        self._day = ""
        if self._error:
            self._note()
        self.selectionChanged.emit()

    @Slot(str, str, str, result=bool)
    def save(self, recipient_cap, bcc_min, bcc_max):
        if not self._has_access() or not self._day:
            self._note("Open a day in your sending schedule.", True)
            return False
        if not self._idle():
            self._note("Stop the current run before editing limits.", True)
            return False
        try:
            raw = (recipient_cap, bcc_min, bcc_max)
            if any(not re.fullmatch(r"[0-9]+", value) for value in raw):
                raise ValueError("Enter positive whole numbers in all fields.")
            cap, minimum, maximum = map(int, raw)
            bcc = _range([minimum, maximum])
            _check_cap(cap, maximum)
            max_emails = cap // maximum
            emails = [min(self._days[self._day]["emails"][0], max_emails), max_emails]
            updated, folders = _edit(self._source, self._folder, self._day, emails, bcc, cap)
            _replace(self._path, self._source, updated)
        except (OSError, ValueError, yaml.YAMLError) as exc:
            self._note(f"Cannot save limits: {exc}", True)
            return False
        self._source, self._days = updated, folders[self._folder]
        day, self._day = self._day, ""
        if self._on_saved:
            self._on_saved(folders)
        self.rowsChanged.emit()
        self._note(f"{day} limits saved.")
        self.selectionChanged.emit()
        return True
