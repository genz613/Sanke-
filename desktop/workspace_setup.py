"""The signed-in user's root workspace: find it, create it, and import missing inputs.

Qt-free. Like workspace_manager, it never reads a private file's contents: it checks names,
extensions, sizes and (for .xlsx/.docx) the 2-byte ZIP signature, then copies the file.

Resolution order for the desktop:
  1. the root saved for this account in the local config, if its drive is usable;
  2. D:\\workspace;
  3. <Documents>\\workspace (C drive fallback).
A candidate that already belongs to another account (see the marker file) is skipped, and an
existing root of this account is adopted, so a second login never creates a second workspace.
"""

import json
import logging
import os
import shutil
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from desktop.workspace_manager import MARKER, WorkspaceManager, inspect_workspace, valid_name

DEFAULT_CAMPAIGN = "Campaign 1"
FAILED_FOLDER = "Failed"
MAX_BYTES = 50 * 1024 * 1024

# kind -> (label, required, allowed extensions or None for any)
KINDS = {
    "sender": ("Sender list", True, (".csv", ".xlsx")),
    "recipient": ("Recipient list", True, (".csv", ".xlsx")),
    "body": ("Mail body documents", True, (".docx", ".md")),
    "subject": ("Subject files", True, (".txt",)),
    "attachment": ("Attachments (optional)", False, None),
}
_PROBLEM_KIND = {"sender list missing": "sender", "recipient list missing": "recipient",
                 "no email body": "body", "no subject file": "subject"}
_ZIP_EXT = {".xlsx", ".docx"}


class SetupError(ValueError):
    pass


def documents_dir():
    """The Windows Documents folder (follows OneDrive/folder redirection); ~/Documents elsewhere."""
    if sys.platform == "win32":
        import ctypes
        buf = ctypes.create_unicode_buffer(260)
        if ctypes.windll.shell32.SHGetFolderPathW(None, 5, None, 0, buf) == 0:      # CSIDL_PERSONAL
            return Path(buf.value)
    return Path.home() / "Documents"


def default_candidates():
    return [Path("D:/workspace"), documents_dir() / "workspace"]


def is_temporary(path):
    """True for anything under the system temp folder (tool scratch space included): never a production root."""
    try:
        Path(path).resolve().relative_to(Path(tempfile.gettempdir()).resolve())
        return True
    except ValueError:
        return False


def _owner(root):
    try:
        return json.loads((root / MARKER).read_text(encoding="utf-8")).get("owner", "")
    except (OSError, ValueError, AttributeError):
        return ""


def _usable(root, owner):
    """Create root if needed and prove it is writable. False if the drive is missing, read-only or foreign."""
    try:
        if root.exists() and not root.is_dir():
            return False
        other = _owner(root)
        if (root / MARKER).exists() and other != owner:
            return False
        root.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=root):
            pass
        return True
    except OSError:
        return False


@dataclass(frozen=True)
class WorkspaceStatus:
    root: str
    created: bool                  # this call created the root folder
    campaigns: tuple               # ((name, (missing kinds...)), ...)

    @property
    def missing(self):
        return {name: kinds for name, kinds in self.campaigns if kinds}

    @property
    def ready(self):
        return bool(self.campaigns) and not self.missing


class WorkspaceLocator:
    """Per-user root workspace. config_path is a local JSON file: {"users": {email: {"root": ...}}}."""

    def __init__(self, config_path, candidates=None, allow_temp=False):
        self.config_path = Path(config_path)
        self._candidates = candidates
        self._allow_temp = allow_temp          # tests only: their tmp folders live under %TEMP%

    # ------------------------------------------------------------ config
    def _load(self):
        try:
            data = json.loads(self.config_path.read_text(encoding="utf-8"))
            return data if isinstance(data.get("users"), dict) else {"users": {}}
        except (OSError, ValueError, AttributeError):
            return {"users": {}}

    def configured_root(self, owner):
        entry = self._load()["users"].get(owner.lower(), {})
        return Path(entry["root"]) if entry.get("root") else None

    def save(self, owner, root):
        data = self._load()
        data["users"][owner.lower()] = {"root": str(root), "saved_at": datetime.now(timezone.utc).isoformat()}
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.config_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(tmp, self.config_path)

    # ------------------------------------------------------------ resolution
    def resolve(self, owner, *, flat=False):
        """Return (root, created). Raises SetupError if no location is usable."""
        owner = owner.lower()
        configured = self.configured_root(owner)
        candidates = [configured] if configured else []
        candidates += [Path(c) for c in (self._candidates or default_candidates()) if Path(c) != configured]
        if flat:
            candidates = [p.with_name("workspace") if p.name.lower() == "botworkspace" else p for p in candidates]
        tried = []
        for root in candidates:
            if flat and (root.is_symlink() or getattr(root, "is_junction", lambda: False)()):
                continue
            if is_temporary(root) and not self._allow_temp:
                tried.append(f"{root} (temporary folder, refused)")
                continue
            existed = root.is_dir()
            if _usable(root, owner):
                if not (root / MARKER).exists():
                    try:
                        with (root / MARKER).open("x", encoding="utf-8") as f:
                            json.dump({"owner": owner, "created": datetime.now(timezone.utc).isoformat()}, f)
                    except FileExistsError:
                        if _owner(root) != owner:
                            continue
                return root, not existed
            tried.append(str(root))
        raise SetupError("No usable workspace location. Tried: " + "; ".join(tried))

    def account_status(self, owner, full_name):
        """One desktop account owns the workspace itself. Its name is only a label."""
        name = " ".join(full_name.split())
        if not name:
            raise SetupError("The signed-in account has no full name.")
        root, created = self.resolve(owner, flat=True)
        marker = root / MARKER
        data = json.loads(marker.read_text(encoding="utf-8"))
        if data.get("owner") != owner.lower():
            raise SetupError("This workspace belongs to another account.")
        created = created or "campaign" not in data
        if data.get("campaign") != name:
            data["campaign"] = name
            with tempfile.NamedTemporaryFile(mode="w", dir=root, encoding="utf-8", delete=False) as tmp:
                json.dump(data, tmp)
            os.replace(tmp.name, marker)
        try:
            (root / FAILED_FOLDER).mkdir(exist_ok=True)
        except OSError:
            # Diagnostics are best effort. The checker will try again on a failure.
            logging.getLogger(__name__).warning("Could not create the workspace's Failed folder.")
        return check(root, created)

    @staticmethod
    def owns(root, owner, name):
        try:
            data = json.loads((root / MARKER).read_text(encoding="utf-8"))
            return data.get("owner") == owner.lower() and data.get("campaign") == name
        except (OSError, ValueError, AttributeError):
            return False

    def status(self, owner, campaign=DEFAULT_CAMPAIGN):
        """Resolve the root, make sure it has at least one campaign folder, and report what is missing."""
        root, created = self.resolve(owner)
        manager = WorkspaceManager(root)
        if not manager.list():
            manager.create(campaign)
        return check(root, created)


def check(root, created=False):
    """Current state of an existing root. Adds missing layout folders; never touches files."""
    manager = WorkspaceManager(root)
    for info in manager.list():
        (Path(info.path) / "Body").mkdir(exist_ok=True)
        if Path(info.path) != Path(root):
            (Path(info.path) / "Attachments").mkdir(exist_ok=True)
    campaigns = tuple((w.name, tuple(_PROBLEM_KIND[p] for p in w.problems)) for w in manager.list())
    return WorkspaceStatus(str(root), created, campaigns)


def rename_campaign(root, old, new):
    """Rename a campaign folder during first-time setup. Refuses to merge into an existing folder."""
    if old == new:
        return
    if not valid_name(new):
        raise SetupError(f"Invalid campaign name: {new!r}")
    src, dst = Path(root) / old, Path(root) / new
    if dst.exists():
        raise SetupError(f"A campaign named '{new}' already exists.")
    src.rename(dst)


def _check_source(src, kind):
    label, _, exts = KINDS[kind]
    p = Path(src)
    if not p.is_file():
        raise SetupError(f"Not a file: {p.name}")
    ext = p.suffix.lower()
    if exts and ext not in exts:
        raise SetupError(f"{p.name}: {label} must be {' or '.join(exts)}")
    if p.name.startswith("~$"):
        raise SetupError(f"{p.name} is an Office lock file, not a document.")
    size = p.stat().st_size
    if size == 0:
        raise SetupError(f"{p.name} is empty.")
    if size > MAX_BYTES:
        raise SetupError(f"{p.name} is larger than {MAX_BYTES // (1024 * 1024)} MB.")
    if ext in _ZIP_EXT:
        with open(p, "rb") as f:               # file signature only; contents are not read
            if f.read(2) != b"PK":
                raise SetupError(f"{p.name} is not a valid {ext} file.")
    return p


def _destination(campaign_dir, kind, src):
    if kind in ("sender", "recipient"):
        stem = "sender_list" if kind == "sender" else "recipient_list"
        existing = [e for e in (".csv", ".xlsx") if (campaign_dir / (stem + e)).exists()]
        if existing:
            raise SetupError(f"{KINDS[kind][0]} already exists ({stem}{existing[0]}); it is not replaced.")
        return campaign_dir / (stem + src.suffix.lower())
    folder = {"body": "Body", "attachment": "Attachments", "subject": ""}[kind]
    return (campaign_dir / folder / src.name) if folder else campaign_dir / src.name


def import_file(campaign_dir, kind, src):
    """Copy one validated file into the campaign. Never overwrites; returns the destination path."""
    if kind not in KINDS:
        raise SetupError(f"Unknown file type: {kind}")
    campaign_dir = Path(campaign_dir)
    src = _check_source(src, kind)
    if campaign_dir.resolve() in src.resolve().parents:
        raise SetupError(f"{src.name} is already inside this workspace.")
    dest = _destination(campaign_dir, kind, src)
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        fout = open(dest, "xb")                                       # "x": fails if dest exists
    except FileExistsError:
        raise SetupError(f"{dest.name} already exists in the workspace; it is not replaced.") from None
    try:
        with fout, open(src, "rb") as fin:
            shutil.copyfileobj(fin, fout)
    except OSError:
        dest.unlink(missing_ok=True)                                  # only the partial copy we created
        raise
    shutil.copystat(src, dest)
    return dest


def missing_kinds(campaign_dir):
    return tuple(_PROBLEM_KIND[p] for p in inspect_workspace(campaign_dir).problems)
