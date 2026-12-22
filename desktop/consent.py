"""Recorded, verifiable recipient-consent gate for live promotional campaigns.

A campaign folder may only run live while it holds a ``consent.json`` that

* names an accepted consent basis and an evidence file (for example an export of
  opt-in sign-ups) whose SHA-256 is recorded,
* is bound to the exact recipient list by SHA-256, so editing the list after
  consent was recorded invalidates it,
* states how recipients opt out, who attested it and until when it is valid,
* carries an HMAC seal made with a per-installation key, so hand edits are detected.

Hashing reads file bytes at run time on the user's machine; no contents are
displayed or logged. This is tamper-evidence and a deliberate checkpoint, not a
legal determination: the attesting person remains responsible for the basis.
"""

import hashlib
import hmac
import json
import os
import secrets
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from desktop.engine_controller import StartRefused
from desktop.workspace_manager import WorkspaceManager

CONSENT_FILE = "consent.json"
VERSION = 1
DEFAULT_VALID_DAYS = 180

BASES = {
    "explicit_opt_in": "Recipient explicitly opted in (sign-up form, checkbox, reply)",
    "in_store_signup": "Recipient signed up in the store (birthday club, loyalty card)",
    "existing_customer_with_optout": "Existing customer of this business, every message offers a working opt-out",
}


class ConsentError(ValueError):
    pass


def sha256_file(path, chunk=1 << 20):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(chunk), b""):
            h.update(block)
    return h.hexdigest()


def load_or_create_key(key_path):
    p = Path(key_path)
    if p.exists():
        return p.read_bytes()
    p.parent.mkdir(parents=True, exist_ok=True)
    key = secrets.token_bytes(32)
    p.write_bytes(key)
    return key


@dataclass
class ConsentRecord:
    version: int
    campaign: str
    basis: str
    basis_note: str
    evidence_file: str
    evidence_sha256: str
    recipient_list_file: str
    recipient_list_sha256: str
    recipients_attested: int
    optout_method: str
    attested_by: str
    recorded_at: str
    expires_at: str
    seal: str = ""


def _canonical(rec):
    d = asdict(rec)
    d.pop("seal")
    return json.dumps(d, sort_keys=True, separators=(",", ":")).encode()


def _seal(rec, key):
    return hmac.new(key, _canonical(rec), hashlib.sha256).hexdigest()


def _recipient_list(folder):
    # The engine prefers CSV over XLSX, even on case-insensitive filesystems.
    for f in sorted(os.listdir(folder), key=str.lower):
        if f.lower() in ("recipient_list.xlsx", "recipient_list.csv"):
            return Path(folder) / f
    return None


def record_consent(campaign_dir, *, basis, evidence_path, optout_method, attested_by,
                   recipients_attested, key_path, basis_note="", valid_days=DEFAULT_VALID_DAYS, now=None):
    if basis not in BASES:
        raise ConsentError(f"unsupported consent basis: {basis!r}")
    if not (optout_method or "").strip():
        raise ConsentError("an opt-out method is required")
    if not (attested_by or "").strip():
        raise ConsentError("the attesting person is required")
    if int(recipients_attested) <= 0:
        raise ConsentError("recipient count must be positive")
    evidence = Path(evidence_path)
    if not evidence.is_file():
        raise ConsentError("the consent evidence file does not exist")
    recipients = _recipient_list(campaign_dir)
    if recipients is None:
        raise ConsentError("the campaign has no recipient list to bind consent to")
    now = now or datetime.now(timezone.utc)
    rec = ConsentRecord(
        version=VERSION, campaign=Path(campaign_dir).name, basis=basis, basis_note=basis_note,
        evidence_file=str(evidence), evidence_sha256=sha256_file(evidence),
        recipient_list_file=recipients.name, recipient_list_sha256=sha256_file(recipients),
        recipients_attested=int(recipients_attested), optout_method=optout_method.strip(),
        attested_by=attested_by.strip(), recorded_at=now.isoformat(),
        expires_at=(now + timedelta(days=valid_days)).isoformat())
    rec.seal = _seal(rec, load_or_create_key(key_path))
    (Path(campaign_dir) / CONSENT_FILE).write_text(json.dumps(asdict(rec), indent=2), encoding="utf-8")
    return rec


def verify_consent(campaign_dir, key_path, now=None):
    """Return (ok, reasons). Reasons never include file contents."""
    folder = Path(campaign_dir)
    path = folder / CONSENT_FILE
    if not path.is_file():
        return False, ["no consent record"]
    try:
        rec = ConsentRecord(**json.loads(path.read_text(encoding="utf-8")))
    except Exception:
        return False, ["consent record is unreadable"]
    problems = []
    kp = Path(key_path)
    if not kp.is_file() or not hmac.compare_digest(rec.seal, _seal(rec, kp.read_bytes())):
        return False, ["consent record failed its integrity check"]
    if rec.version != VERSION:
        problems.append("unsupported consent record version")
    if rec.basis not in BASES:
        problems.append("unsupported consent basis")
    if not rec.optout_method.strip():
        problems.append("no opt-out method")
    now = now or datetime.now(timezone.utc)
    try:
        if now > datetime.fromisoformat(rec.expires_at):
            problems.append("consent record has expired")
    except ValueError:
        problems.append("consent expiry is invalid")
    recipients = folder / rec.recipient_list_file
    if rec.campaign != folder.name:
        problems.append("consent record belongs to a different campaign")
    if not recipients.is_file():
        problems.append("recipient list is missing")
    elif recipients != _recipient_list(folder):
        problems.append("active recipient list changed after consent was recorded")
    elif sha256_file(recipients) != rec.recipient_list_sha256:
        problems.append("recipient list changed after consent was recorded")
    evidence = Path(rec.evidence_file)
    if not evidence.is_file():
        problems.append("consent evidence file is missing")
    elif sha256_file(evidence) != rec.evidence_sha256:
        problems.append("consent evidence file changed after it was recorded")
    return (not problems), problems


def consent_start_guard(workspace_root, key_path, now=None):
    """A start guard for EngineController: every campaign the engine would process must verify."""
    def guard():
        failures = []
        for info in WorkspaceManager(workspace_root).list():
            if not info.has_recipient_list:
                continue  # the engine has nothing to send for it
            ok, reasons = verify_consent(info.path, key_path, now)
            if not ok:
                failures.append(f"{info.name}: {'; '.join(reasons)}")
        if failures:
            raise StartRefused("Live run blocked, consent not verified for: " + " | ".join(failures))
    return guard
