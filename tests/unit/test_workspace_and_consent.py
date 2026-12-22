"""Workspace listing and the consent gate. Synthetic temp folders and dummy bytes only."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from desktop.consent import CONSENT_FILE, ConsentError, consent_start_guard, record_consent, verify_consent
from desktop.engine_controller import StartRefused
from desktop.workspace_manager import WorkspaceError, WorkspaceManager


def make_campaign(root, name="Demo", *, recipients=True):
    c = root / name
    (c / "Body").mkdir(parents=True)
    (c / "sender_list.xlsx").write_bytes(b"dummy-senders")
    if recipients:
        (c / "recipient_list.xlsx").write_bytes(b"dummy-recipients")
    (c / "subjects.txt").write_bytes(b"dummy")
    (c / "Body" / "1.docx").write_bytes(b"dummy")
    return c


@pytest.fixture
def env(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    evidence = tmp_path / "optin_export.csv"
    evidence.write_bytes(b"synthetic opt-in evidence")
    return root, evidence, tmp_path / "keys" / "consent.key"


def consent(c, evidence, key, **kw):
    args = dict(basis="explicit_opt_in", evidence_path=evidence, optout_method="reply STOP",
                attested_by="Test Admin", recipients_attested=10, key_path=key)
    args.update(kw)
    return record_consent(c, **args)


# ------------------------------------------------------------- workspace manager
def test_listing_reports_structure_without_reading_files(env):
    root, _, _ = env
    make_campaign(root, "Ready")
    make_campaign(root, "NoRecipients", recipients=False)
    info = {w.name: w for w in WorkspaceManager(root).list()}
    assert info["Ready"].ready and info["Ready"].body_files == 1 and info["Ready"].subject_files == 1
    assert not info["NoRecipients"].ready and "recipient list missing" in info["NoRecipients"].problems


def test_create_makes_an_empty_layout_and_never_overwrites(env):
    root, _, _ = env
    m = WorkspaceManager(root)
    created = m.create("New Shop")
    assert (root / "New Shop" / "Body").is_dir() and not created.ready
    with pytest.raises(WorkspaceError):
        m.create("New Shop")


@pytest.mark.parametrize("bad", ["", "..", "../x", "a/b", "a\\b", ".hidden", "x" * 65])
def test_unsafe_workspace_names_are_rejected(env, bad):
    with pytest.raises(WorkspaceError):
        WorkspaceManager(env[0]).path_of(bad)


def test_missing_root_lists_nothing(tmp_path):
    assert WorkspaceManager(tmp_path / "nope").list() == []


# ------------------------------------------------------------------ consent gate
def test_a_recorded_consent_verifies(env):
    root, evidence, key = env
    c = make_campaign(root)
    consent(c, evidence, key)
    assert verify_consent(c, key) == (True, [])
    assert (c / CONSENT_FILE).is_file()


def test_no_record_means_no_live_run(env):
    root, _, key = env
    c = make_campaign(root)
    assert verify_consent(c, key) == (False, ["no consent record"])


def test_adding_a_preferred_csv_invalidates_xlsx_consent(env):
    root, evidence, key = env
    c = make_campaign(root)
    consent(c, evidence, key)
    (c / "recipient_list.csv").write_bytes(b"other recipients")
    with pytest.raises(StartRefused, match="active recipient list changed"):
        consent_start_guard(root, key)()


def test_changing_the_recipient_list_invalidates_consent(env):
    root, evidence, key = env
    c = make_campaign(root)
    consent(c, evidence, key)
    (c / "recipient_list.xlsx").write_bytes(b"dummy-recipients-plus-new-people")
    ok, reasons = verify_consent(c, key)
    assert not ok and "recipient list changed after consent was recorded" in reasons


def test_changing_the_evidence_invalidates_consent(env):
    root, evidence, key = env
    c = make_campaign(root)
    consent(c, evidence, key)
    evidence.write_bytes(b"edited")
    ok, reasons = verify_consent(c, key)
    assert not ok and "consent evidence file changed after it was recorded" in reasons


def test_hand_editing_the_record_is_detected(env):
    root, evidence, key = env
    c = make_campaign(root)
    consent(c, evidence, key)
    path = c / CONSENT_FILE
    data = json.loads(path.read_text())
    data["recipients_attested"] = 999999
    path.write_text(json.dumps(data))
    assert verify_consent(c, key) == (False, ["consent record failed its integrity check"])


def test_a_record_made_with_another_key_is_rejected(env):
    root, evidence, key = env
    c = make_campaign(root)
    consent(c, evidence, key)
    other = key.parent / "other.key"
    other.write_bytes(b"x" * 32)
    assert not verify_consent(c, other)[0]


def test_expired_consent_is_rejected(env):
    root, evidence, key = env
    c = make_campaign(root)
    consent(c, evidence, key, valid_days=1)
    later = datetime.now(timezone.utc) + timedelta(days=2)
    ok, reasons = verify_consent(c, key, now=later)
    assert not ok and "consent record has expired" in reasons


@pytest.mark.parametrize("kw, text", [
    ({"basis": "purchased_list"}, "unsupported consent basis"),
    ({"optout_method": "  "}, "opt-out"),
    ({"attested_by": ""}, "attesting person"),
    ({"recipients_attested": 0}, "recipient count"),
])
def test_incomplete_consent_cannot_be_recorded(env, kw, text):
    root, evidence, key = env
    c = make_campaign(root)
    with pytest.raises(ConsentError, match=text):
        consent(c, evidence, key, **kw)
    assert not (c / CONSENT_FILE).exists()


def test_missing_evidence_cannot_be_recorded(env):
    root, _, key = env
    c = make_campaign(root)
    with pytest.raises(ConsentError, match="evidence"):
        consent(c, root / "missing.csv", key)


def test_start_guard_blocks_unless_every_sendable_campaign_verifies(env):
    root, evidence, key = env
    good = make_campaign(root, "Good")
    bad = make_campaign(root, "Bad")
    make_campaign(root, "NoList", recipients=False)   # nothing to send: not checked
    consent(good, evidence, key)
    guard = consent_start_guard(root, key)
    with pytest.raises(StartRefused, match="Bad: no consent record") as e:
        guard()
    assert "Good" not in str(e.value) and "NoList" not in str(e.value)
    consent(bad, evidence, key)
    guard()  # now passes
