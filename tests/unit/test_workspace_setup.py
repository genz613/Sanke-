"""Per-user root workspace: location fallback, folder creation, missing-file import. Synthetic files only."""

import json
import string
from pathlib import Path

import pytest

from desktop.workspace_setup import (
    MARKER,
    SetupError,
    WorkspaceLocator,
    check,
    import_file,
    missing_kinds,
    rename_campaign,
)

OWNER = "user@example.test"


def make(tmp_path, name, data=b"synthetic\n"):
    p = tmp_path / "src" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    return p


def fill(tmp_path, campaign):
    import_file(campaign, "sender", make(tmp_path, "senders.csv", b"email\nsim1@example.test\n"))
    import_file(campaign, "recipient", make(tmp_path, "recipients.xlsx", b"PK\x03\x04synthetic"))
    import_file(campaign, "body", make(tmp_path, "body1.docx", b"PK\x03\x04synthetic"))
    import_file(campaign, "subject", make(tmp_path, "subjects.txt", b"Synthetic subject\n"))


@pytest.fixture
def drives(tmp_path):
    d, c = tmp_path / "D" / "BotWorkspace", tmp_path / "Docs" / "BotWorkspace"
    return d, c, WorkspaceLocator(tmp_path / "cfg" / "workspace.json", candidates=[d, c], allow_temp=True)


def test_flat_workspace_replaces_old_saved_path_and_keeps_accounts_separate(drives, tmp_path):
    d, c, locator = drives
    locator.save(OWNER, d)
    workspace = d.with_name("workspace")
    workspace.mkdir(parents=True)
    first = locator.account_status(OWNER, "Dhruv Patel")
    assert first.created and first.root == str(workspace)
    assert list(first.missing) == ["Dhruv Patel"] and not d.exists()
    fill(tmp_path, workspace)
    assert locator.account_status(OWNER, "Dhruv Patel").ready
    assert {p.name for p in workspace.iterdir() if p.is_dir()} == {"Body", "Failed"}
    other = locator.account_status("second@example.test", "Piyush")
    assert other.root == str(c.with_name("workspace")) and not other.ready
    assert (Path(other.root) / "Failed").is_dir()
    assert not locator.owns(workspace, "second@example.test", "Piyush")
    assert locator.owns(workspace, OWNER, "Dhruv Patel")


def test_first_time_creates_root_on_d_with_layout(drives):
    d, c, loc = drives
    st = loc.status(OWNER)
    assert st.root == str(d) and st.created and not c.exists()
    assert json.loads((d / MARKER).read_text())["owner"] == OWNER
    assert st.campaigns == (("Campaign 1", ("sender", "recipient", "subject", "body")),)
    assert (d / "Campaign 1" / "Body").is_dir() and (d / "Campaign 1" / "Attachments").is_dir()
    assert not st.ready


def test_d_drive_failure_falls_back_to_documents(tmp_path):
    blocker = tmp_path / "D"
    blocker.write_text("not a folder")                      # D:\ unusable: mkdir under a file fails
    c = tmp_path / "Docs" / "BotWorkspace"
    loc = WorkspaceLocator(tmp_path / "cfg.json", candidates=[blocker / "BotWorkspace", c], allow_temp=True)
    root, created = loc.resolve(OWNER)
    assert root == c and created


def test_missing_drive_letter_falls_back(tmp_path):
    free = next((f"{x}:/" for x in reversed(string.ascii_uppercase) if not Path(f"{x}:/").exists()), None)
    if free is None:
        pytest.skip("every drive letter is in use")
    c = tmp_path / "Docs" / "BotWorkspace"
    loc = WorkspaceLocator(tmp_path / "cfg.json", candidates=[Path(free) / "BotWorkspace", c], allow_temp=True)
    assert loc.resolve(OWNER)[0] == c


def test_no_usable_location_is_a_clear_error(tmp_path):
    blocker = tmp_path / "f"
    blocker.write_text("x")
    loc = WorkspaceLocator(tmp_path / "cfg.json", candidates=[blocker / "a", blocker / "b"], allow_temp=True)
    with pytest.raises(SetupError, match="No usable workspace location"):
        loc.resolve(OWNER)


def test_repeated_login_reuses_root_and_never_duplicates(drives):
    d, c, loc = drives
    loc.status(OWNER)
    st2 = loc.status(OWNER)
    assert st2.root == str(d) and not st2.created and not c.exists()
    assert [p.name for p in d.iterdir() if p.is_dir()] == ["Campaign 1"]


def test_configured_root_wins_and_is_saved_per_user(drives, tmp_path):
    d, c, loc = drives
    custom = tmp_path / "Custom"
    loc.save(OWNER.upper(), custom)                         # e-mail case does not matter
    assert loc.configured_root(OWNER) == custom
    assert loc.resolve(OWNER) == (custom, True) and not d.exists()


def test_configured_root_on_lost_drive_falls_back(drives, tmp_path):
    d, c, loc = drives
    blocker = tmp_path / "gone"
    blocker.write_text("x")
    loc.save(OWNER, blocker / "BotWorkspace")
    assert loc.resolve(OWNER)[0] == d


def test_another_accounts_root_is_not_taken(drives):
    d, c, loc = drives
    d.mkdir(parents=True)
    (d / MARKER).write_text(json.dumps({"owner": "other@example.test"}))
    assert loc.resolve(OWNER)[0] == c


def test_existing_unmarked_folder_is_adopted_not_overwritten(drives):
    d, c, loc = drives
    (d / "Old").mkdir(parents=True)
    keep = d / "Old" / "sender_list.csv"
    keep.write_bytes(b"synthetic-original")
    st = loc.status(OWNER)
    assert st.root == str(d) and not st.created and keep.read_bytes() == b"synthetic-original"
    assert dict(st.campaigns)["Old"] == ("recipient", "subject", "body")     # sender already there


def test_corrupt_config_is_ignored(drives):
    d, c, loc = drives
    loc.config_path.parent.mkdir(parents=True)
    loc.config_path.write_text("{not json")
    assert loc.resolve(OWNER)[0] == d
    loc.save(OWNER, d)
    assert loc.configured_root(OWNER) == d


def test_import_fills_missing_items_until_ready(drives, tmp_path):
    d, c, loc = drives
    camp = d / "Campaign 1"
    loc.status(OWNER)
    fill(tmp_path, camp)
    import_file(camp, "attachment", make(tmp_path, "note.pdf", b"%PDF-synthetic"))
    assert missing_kinds(camp) == ()
    assert (camp / "sender_list.csv").exists() and (camp / "recipient_list.xlsx").exists()
    assert (camp / "Body" / "body1.docx").exists() and (camp / "Attachments" / "note.pdf").exists()
    assert check(d).ready


@pytest.mark.parametrize("kind,name,data,msg", [
    ("sender", "senders.txt", b"x", "must be"),
    ("subject", "subjects.csv", b"x", "must be"),
    ("body", "body.docx", b"not a zip", "not a valid"),
    ("recipient", "list.xlsx", b"junk", "not a valid"),
    ("sender", "empty.csv", b"", "is empty"),
    ("body", "~$lock.docx", b"PK..", "lock file"),
])
def test_invalid_sources_are_refused(drives, tmp_path, kind, name, data, msg):
    d, c, loc = drives
    loc.status(OWNER)
    with pytest.raises(SetupError, match=msg):
        import_file(d / "Campaign 1", kind, make(tmp_path, name, data))
    assert missing_kinds(d / "Campaign 1") == ("sender", "recipient", "subject", "body")


def test_existing_files_are_never_replaced(drives, tmp_path):
    d, c, loc = drives
    camp = d / "Campaign 1"
    loc.status(OWNER)
    fill(tmp_path, camp)
    before = {p: p.read_bytes() for p in camp.rglob("*") if p.is_file()}
    for kind, name in (("sender", "other.xlsx"), ("recipient", "r.csv"), ("subject", "subjects.txt"),
                       ("body", "body1.docx")):
        data = b"PK\x03\x04new" if name.endswith((".xlsx", ".docx")) else b"new"
        with pytest.raises(SetupError, match="not replaced"):
            import_file(camp, kind, make(tmp_path, "again/" + name, data))
    assert {p: p.read_bytes() for p in camp.rglob("*") if p.is_file()} == before


def test_file_already_inside_workspace_is_refused(drives):
    d, c, loc = drives
    loc.status(OWNER)
    inside = d / "Campaign 1" / "Attachments" / "a.txt"
    inside.write_bytes(b"x")
    with pytest.raises(SetupError, match="already inside"):
        import_file(d / "Campaign 1", "subject", inside)


def test_rename_first_campaign(drives):
    d, c, loc = drives
    loc.status(OWNER)
    rename_campaign(d, "Campaign 1", "Spring")
    assert (d / "Spring" / "Body").is_dir()
    (d / "Other").mkdir()
    with pytest.raises(SetupError, match="already exists"):
        rename_campaign(d, "Spring", "Other")
    with pytest.raises(SetupError, match="Invalid"):
        rename_campaign(d, "Spring", "../x")


def test_temporary_folders_are_never_production_roots(tmp_path):
    # tmp_path lives under the system temp folder, like any tool scratch space
    d, c = tmp_path / "D" / "BotWorkspace", tmp_path / "Docs" / "BotWorkspace"
    loc = WorkspaceLocator(tmp_path / "cfg.json", candidates=[d, c])
    with pytest.raises(SetupError, match="temporary folder, refused"):
        loc.resolve(OWNER)
    assert not d.exists() and not c.exists()
