"""Campaign workspace folders: names, structure and counts only.

Only the workspace marker is read. Campaign inputs are checked by name and extension.
"""

import json
import os
import re
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.-]{0,63}$")
_SENDER = re.compile(r"^sender_list\.(csv|xlsx)$", re.I)
_RECIPIENT = re.compile(r"^recipient_list\.(csv|xlsx)$", re.I)
_BODY_EXT = {".docx", ".md"}
MARKER = ".botworkspace.json"


def campaign_paths(root):
    """Map display names to storage. A signed-in flat workspace never enumerates subfolders."""
    if not root or not Path(root).is_dir():
        return {}
    root = Path(root)
    marker = root / MARKER
    if marker.exists():
        try:
            data = json.loads(marker.read_text(encoding="utf-8"))
            if "campaign" in data:
                name = data["campaign"]
                return {name: root} if isinstance(name, str) and name else {}
        except (OSError, ValueError, TypeError):
            return {}
    return {p.name: p for p in sorted(root.iterdir(), key=lambda p: p.name.lower())
            if p.is_dir() and p.name.lower() != "report" and not p.name.startswith(".")
            and p.resolve().parent == root.resolve()}


class WorkspaceError(ValueError):
    pass


@dataclass(frozen=True)
class WorkspaceInfo:
    name: str
    path: str
    has_sender_list: bool
    has_recipient_list: bool
    subject_files: int
    body_files: int
    has_database: bool
    has_consent_record: bool
    modified: str = ""
    problems: tuple = field(default=())

    @property
    def ready(self):
        return not self.problems


def valid_name(name):
    return bool(_NAME.match(name or "")) and name not in (".", "..")


def inspect_workspace(path):
    p = Path(path)
    senders = recipients = subjects = bodies = 0
    has_db = has_consent = False
    for entry in os.scandir(p):
        if entry.is_file():
            n = entry.name
            senders += bool(_SENDER.match(n))
            recipients += bool(_RECIPIENT.match(n))
            subjects += n.lower().endswith(".txt")
            has_db |= n.lower() == "automation.db"
            has_consent |= n.lower() == "consent.json"
        elif entry.is_dir() and entry.name.lower() == "body":
            bodies += sum(
                1 for f in os.scandir(entry.path)
                if f.is_file() and Path(f.name).suffix.lower() in _BODY_EXT and not f.name.startswith("~$"))
    problems = []
    if not senders:
        problems.append("sender list missing")
    if not recipients:
        problems.append("recipient list missing")
    if not subjects:
        problems.append("no subject file")
    if not bodies:
        problems.append("no email body")
    mtime = datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
    return WorkspaceInfo(p.name, str(p), bool(senders), bool(recipients), subjects, bodies,
                         has_db, has_consent, mtime, tuple(problems))


class WorkspaceManager:
    def __init__(self, root):
        self.root = Path(root)

    def list(self):
        return [replace(inspect_workspace(folder), name=name)
                for name, folder in campaign_paths(self.root).items()]

    def path_of(self, name):
        if not valid_name(name):
            raise WorkspaceError(f"invalid workspace name: {name!r}")
        return self.root / name

    def create(self, name):
        """Create an empty campaign folder with the expected layout. Never overwrites."""
        p = self.path_of(name)
        if p.exists():
            raise WorkspaceError(f"workspace already exists: {name}")
        (p / "Body").mkdir(parents=True)
        return inspect_workspace(p)
