"""Recipients prototype: categories with reasons, suppression, import/export and paging. example.test data only."""

import csv
import hashlib
import subprocess
import sys
import time
from pathlib import Path

import pytest

from desktop import recipient_files
from desktop.recipient_browser import CATEGORIES, RecipientIndex, malformed_reason, too_long_reason
from desktop.recipients_prototype import synthetic_list, write_synthetic_files

PEOPLE = [f"p{i:03d}@main.example.test" for i in range(40)]           # makes main.example.test a frequent domain


def _sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def test_each_row_has_exactly_one_category_and_totals_add_up():
    rows = PEOPLE + ["P000@MAIN.example.test", "bad-address", "info@main.example.test", "p100@mian.example.test",
                     f"{'x' * 65}@main.example.test", "p001@main.example.test", "gone@main.example.test",
                     "done@main.example.test"]
    ix = RecipientIndex(rows, excluded=["DONE@main.example.test"], suppressed=["gone@main.example.test"])
    t = ix.totals
    assert {k: t[k] for k in CATEGORIES} == {"malformed": 1, "too_long": 1, "duplicate": 2, "suppressed": 1,
                                             "typo": 1, "role": 1, "excluded": 1, "eligible": 40}
    assert sum(t[k] for k in CATEGORIES) == t["total"] == len(rows)
    assert t["invalid"] == 2 and t["review"] == 2 and t["unique"] == 44
    assert ix.category[0] == "eligible" and ix.category[40] == "duplicate"   # the first occurrence keeps its category
    assert ix.emails == rows                                                 # nothing is corrected or changed


@pytest.mark.parametrize("email, reason", [
    ("", "empty cell"), ("a b@x.example.test", "contains a space"), ("ax.example.test", "no @ sign"),
    ("a@b@x.example.test", "more than one @ sign"), ("@x.example.test", "nothing before the @"),
    ("a@", "nothing after the @"), ("a..b@x.example.test", "dot in the wrong place before the @"),
    ("a@example", "domain has no dot (e.g. missing .com)"), ("a@x..example.test", "dot in the wrong place in the domain"),
    ("a@x_y.example.test", "character not allowed in the domain"), ("a@x.example.t3st", "domain ending is not letters (e.g. .com)"),
    ("a(b)@x.example.test", "character not allowed before the @"), ("ok.name+tag@x.example.test", ""),
])
def test_malformed_reasons_are_specific(email, reason):
    assert malformed_reason(email) == reason


def test_too_long_role_and_typo_reasons_explain_the_flag_without_correcting():
    assert too_long_reason(f"{'a' * 65}@x.example.test") == "65 characters before the @ (limit 64)"
    assert "limit 63" in too_long_reason(f"a@{'d' * 64}.example.test")
    assert "limit 254" in too_long_reason(f"a@{'.'.join(['d' * 60] * 5)}.example.test")
    ix = RecipientIndex(PEOPLE + ["noreply@main.example.test", "p900@main.exmaple.test"])
    by = {r["email"]: r for r in ix.query("review")["rows"]}
    assert by["noreply@main.example.test"]["reason"] == "noreply@ is a shared mailbox, not a person"
    assert by["p900@main.exmaple.test"]["reason"] == "may be a typo of main.example.test"
    assert ix.emails[-1] == "p900@main.exmaple.test"


def test_a_domain_is_only_a_typo_when_far_rarer_than_the_one_it_resembles():
    ix = RecipientIndex([f"a{i}@one.example.test" for i in range(30)] + [f"b{i}@two.example.test" for i in range(30)]
                        + ["c@ones.example.test"])
    assert ix.typos == {"ones.example.test": "one.example.test"}       # one/two are both frequent: neither flagged


def test_domain_counts_come_from_usable_first_occurrences():
    ix = RecipientIndex(["x@b.example.test", "y@a.example.test", "z@a.example.test", "z@a.example.test", "nope"])
    assert ix.domain_counts() == [{"domain": "a.example.test", "count": 2}, {"domain": "b.example.test", "count": 1}]


def test_filters_domain_search_and_paging():
    rows = [f"p{i:03d}@{'a' if i % 2 else 'b'}.example.test" for i in range(250)] + ["p001@a.example.test", "broken"]
    ix = RecipientIndex(rows, excluded=["p000@b.example.test"])
    assert ix.query("duplicate")["matches"] == 1 and ix.query("invalid")["rows"][0]["row"] == 252
    assert ix.query("excluded")["matches"] == 1 and ix.query("unique")["matches"] == 250
    assert ix.query("eligible")["matches"] == 249
    a = ix.query(domain="a.example.test")
    assert a["matches"] == 126 and {r["domain"] for r in a["rows"]} == {"a.example.test"}
    assert ix.query(search="P01")["matches"] == 10
    p = ix.query(page=2, page_size=100)
    assert (p["page"], p["pages"], len(p["rows"]), p["rows"][0]["row"]) == (2, 3, 52, 201)
    assert ix.query(page=99, page_size=100)["page"] == 2                # clamped to the last page


def test_import_csv_variants_and_xlsx_read_the_address_column_without_changing_the_file(tmp_path):
    rows = ["a@x.example.test", "b@x.example.test", "c d@x.example.test"]
    cases = {
        "comma.csv": "Name,Email\nA,a@x.example.test\nB,b@x.example.test\n\nC,c d@x.example.test\n".encode(),
        "semi.csv": "Name;E-mail\nA;a@x.example.test\nB;b@x.example.test\nC;c d@x.example.test\n".encode("utf-8-sig"),
        "utf16.csv": "Email\tn\na@x.example.test\t1\nb@x.example.test\t2\nc d@x.example.test\t3\n".encode("utf-16"),
        "noheader.txt": b"a@x.example.test\nb@x.example.test\nc d@x.example.test\n",
    }
    for name, raw in cases.items():
        p = tmp_path / name
        p.write_bytes(raw)
        before = _sha(p)
        emails, _ = recipient_files.read_recipients(p)
        assert emails == rows, name
        assert _sha(p) == before
    assert recipient_files.read_recipients(tmp_path / "utf16.csv")[1]["encoding"] == "UTF-16"
    assert recipient_files.read_recipients(tmp_path / "noheader.txt")[1]["header"] is False
    mixed = tmp_path / "mixed.csv"
    mixed.write_bytes("Email\nren\u00e9@x.example.test\n".encode("cp1252") + b"ok@x.example.test\n")
    emails, info = recipient_files.read_recipients(mixed)
    assert emails == ["ren\u00e9@x.example.test", "ok@x.example.test"] and info["encoding"].startswith("Windows-1252")
    csv_path, xlsx_path = write_synthetic_files(tmp_path, 500)
    assert recipient_files.read_recipients(xlsx_path)[0] == recipient_files.read_recipients(csv_path)[0] \
        == synthetic_list(500)[0]


def test_unreadable_files_give_a_plain_error(tmp_path):
    fake = tmp_path / "fake.xlsx"
    fake.write_text("not a workbook")
    with pytest.raises(recipient_files.RecipientFileError, match="could not be opened as an Excel file"):
        recipient_files.read_recipients(fake)
    doc = tmp_path / "x.doc"
    doc.write_text("x")
    with pytest.raises(recipient_files.RecipientFileError, match="Choose a .csv"):
        recipient_files.read_recipients(doc)
    with pytest.raises(recipient_files.RecipientFileError, match="not found"):
        recipient_files.read_recipients(tmp_path / "missing.csv")


def test_export_writes_four_separate_excel_files_and_never_lists_suppressed_as_eligible(tmp_path):
    src = tmp_path / "in" / "list.csv"
    src.parent.mkdir()
    src.write_text("Email\n" + "\n".join(PEOPLE + ["p000@main.example.test", "=cmd|calc@x", "info@main.example.test",
                                                   "stop@main.example.test"]) + "\n", encoding="utf-8")
    before = _sha(src)
    emails, _ = recipient_files.read_recipients(src)
    ix = RecipientIndex(emails, suppressed=["STOP@main.example.test"])
    out = tmp_path / "out"
    out.mkdir()
    counts = recipient_files.export_lists(ix, out, src)
    assert counts == {"recipients-eligible.csv": 40, "recipients-invalid.csv": 1, "recipients-duplicates.csv": 1,
                      "recipients-needs-review.csv": 1}
    eligible = (out / "recipients-eligible.csv").read_bytes()
    assert eligible.startswith(b"\xef\xbb\xbf") and b"stop@" not in eligible and b"info@" not in eligible
    invalid = list(csv.reader((out / "recipients-invalid.csv").read_text(encoding="utf-8-sig").splitlines()))
    assert invalid[1][:3] == ["42", "'=cmd|calc@x", "Malformed"]        # leading ' so Excel never runs it
    dup = list(csv.reader((out / "recipients-duplicates.csv").read_text(encoding="utf-8-sig").splitlines()))
    assert dup[1] == ["41", "p000@main.example.test", "Duplicate", "same address as row 1"]
    assert _sha(src) == before
    with pytest.raises(recipient_files.RecipientFileError, match="same name as an export file"):
        recipient_files.export_lists(ix, out, out / "recipients-eligible.csv")


def test_suppression_file_round_trip_and_counts(tmp_path):
    path = tmp_path / "s" / "suppression.csv"
    assert recipient_files.load_suppression(path) == set()
    recipient_files.save_suppression(path, {"b@x.example.test", "a@x.example.test"})
    assert recipient_files.load_suppression(path) == {"a@x.example.test", "b@x.example.test"}
    ix = RecipientIndex(["A@x.example.test", "a@x.example.test", "c@x.example.test"],
                        suppressed=recipient_files.load_suppression(path))
    t = ix.totals
    assert (t["suppressed"], t["duplicate"], t["eligible"], t["suppression_list"]) == (1, 1, 1, 2)


def test_large_list_is_indexed_and_paged_quickly():
    emails, excluded = synthetic_list(120_000)
    start = time.perf_counter()
    ix = RecipientIndex(emails, excluded)
    page = ix.query("eligible", domain=ix.domain_counts()[0]["domain"], search="person", page=5)
    assert time.perf_counter() - start < 5
    t = ix.totals
    assert t["total"] == 120_000 and sum(t[k] for k in CATEGORIES) == 120_000
    assert all(t[k] > 0 for k in ("malformed", "too_long", "duplicate", "typo", "role", "excluded"))
    assert len(page["rows"]) == 100 and all(r["email"].endswith(".example.test") for r in page["rows"])


def test_prototype_page_imports_suppresses_and_exports_without_qml_warnings(tmp_path):
    from tests.unit.qml_smoke import _CODE
    (src,) = write_synthetic_files(tmp_path, 3000, xlsx=False)
    before = _sha(src)
    supp, out = (tmp_path / "supp.csv").as_posix(), tmp_path / "out"
    out.mkdir()

    def wait(cond):
        return (f"for _ in range(400):\n    QTest.qWait(25)\n    if not bridge.busy and ({cond}): break\n"
                f"assert {cond}, bridge.message\n")
    code = _CODE.format(
        setup=("from desktop.recipients_prototype import RecipientBrowserBridge, create_engine, synthetic_list\n"
               f"bridge = RecipientBrowserBridge(lambda: synthetic_list(2000), suppression_path={supp!r})"),
        probe=(wait("bridge.totals.get('total') == 2000")
               + f"bridge.importFile({src.as_posix()!r})\n" + wait("bridge.totals.get('total') == 3000")
               + "assert bridge.source['file'] == 'recipients-3000.csv' and 'not changed' in bridge.message\n"
               + "bridge.setFilter('eligible')\n" + wait("bridge.rows and bridge.rows[0]['status'] == 'eligible'")
               + "e = bridge.rows[0]['email']; n = bridge.totals['eligible']; bridge.suppress(e)\n"
               + wait("bridge.totals['suppressed'] == 1") + "assert bridge.totals['eligible'] == n - 1\n"
               + f"bridge.exportTo({out.as_posix()!r})\n" + wait("'Exported' in bridge.message")
               + f"assert e not in open({(out / 'recipients-eligible.csv').as_posix()!r}, encoding='utf-8-sig').read()\n"
               + "bridge.unsuppress(e)\n" + wait("bridge.totals['suppressed'] == 0")
               + "bridge.setFilter('review')\n" + wait("bridge.rows and bridge.rows[0]['status'] in ('typo', 'role')")))
    r = subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).resolve().parents[2],
                       capture_output=True, text=True, timeout=180)
    warnings = [line for line in r.stderr.splitlines() if line.startswith("QML:")]
    errors = [line for line in r.stderr.splitlines() if "of null" not in line]
    assert r.returncode == 0 and not warnings, (errors[-25:], warnings[:3])
    assert _sha(src) == before
    assert recipient_files.load_suppression(tmp_path / "supp.csv") == set()


def test_malformed_and_hostile_input_never_crashes(tmp_path):
    import random
    rnd = random.Random(3)
    cases = {
        "empty.csv": b"",
        "header-only.csv": b"Email\n",
        "nul.csv": b"Email\na@x.example.test\x00\n",
        "huge-field.csv": b"Email\n" + b"a" * 300_000 + b"@x.example.test\n",
        "binary.csv": bytes(rnd.randrange(256) for _ in range(5000)),
        "quotes.csv": b'Email\n"a@x.example.test\nb@x.example.test\n',
    }
    for name, raw in cases.items():
        p = tmp_path / name
        p.write_bytes(raw)
        try:
            emails, _ = recipient_files.read_recipients(p)
        except recipient_files.RecipientFileError:
            continue                                              # a plain message is fine; a crash is not
        RecipientIndex(emails).query()                            # whatever was read can be checked and paged
    xlsx = write_synthetic_files(tmp_path, 200)[1]
    cut = tmp_path / "truncated.xlsx"
    cut.write_bytes(xlsx.read_bytes()[: xlsx.stat().st_size // 2])
    with pytest.raises(recipient_files.RecipientFileError):
        recipient_files.read_recipients(cut)
    assert recipient_files.read_recipients(tmp_path / "empty.csv")[0] == []


def test_keyboard_reaches_cards_domains_and_paging(tmp_path):
    from tests.unit.qml_smoke import _CODE
    code = _CODE.format(
        setup=("from desktop.recipients_prototype import RecipientBrowserBridge, create_engine, synthetic_list\n"
               f"bridge = RecipientBrowserBridge(lambda: synthetic_list(3000), suppression_path={(tmp_path / 's.csv').as_posix()!r})"),
        probe=("from PySide6.QtCore import Qt\n"
               "from PySide6.QtQuick import QQuickItem\n"
               "w = engine.rootObjects()[0]; w.show(); w.requestActivate()\n"
               "def settle():\n"
               "    for _ in range(200):\n"
               "        QTest.qWait(25)\n"
               "        if not bridge.busy: break\n"
               "def find(name, item=None):\n"
               "    item = item or w.contentItem()\n"
               "    if item.objectName() == name: return item\n"
               "    for c in item.childItems():\n"
               "        hit = find(name, c)\n"
               "        if hit: return hit\n"
               "settle(); assert bridge.totals.get('total') == 3000\n"
               "card = find('card_duplicate'); card.forceActiveFocus()\n"
               "QTest.keyClick(w, Qt.Key_Return); settle(); assert bridge.filter == 'duplicate'\n"
               "QTest.keyClick(w, Qt.Key_Tab); settle()\n"
               "assert w.activeFocusItem().objectName() == 'card_review', w.activeFocusItem().objectName()\n"
               "QTest.keyClick(w, Qt.Key_Space); settle(); assert bridge.filter == 'review'\n"
               "card = find('card_all'); card.forceActiveFocus(); QTest.keyClick(w, Qt.Key_Return); settle()\n"
               "QTest.keyClick(w, Qt.Key_PageDown); settle(); assert bridge.page == 1\n"
               "QTest.keyClick(w, Qt.Key_PageDown, Qt.ControlModifier); settle(); assert bridge.page == bridge.pages - 1\n"
               "QTest.keyClick(w, Qt.Key_PageUp, Qt.ControlModifier); settle(); assert bridge.page == 0\n"
               "dl = find('domainList'); dl.forceActiveFocus()\n"
               "QTest.keyClick(w, Qt.Key_Down); QTest.keyClick(w, Qt.Key_Return); settle()\n"
               "assert bridge.domain == bridge.domains[1]['domain'], bridge.domain\n"
               "QTest.keyClick(w, Qt.Key_F, Qt.ControlModifier)\n"
               "assert w.activeFocusItem().objectName() == 'searchField'\n"
               "find('searchField').setProperty('text', 'person'); QTest.keyClick(w, Qt.Key_Escape)\n"
               "assert find('searchField').property('text') == ''\n"))
    r = subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).resolve().parents[2],
                       capture_output=True, text=True, timeout=180)
    warnings = [line for line in r.stderr.splitlines() if line.startswith("QML:")]
    errors = [line for line in r.stderr.splitlines() if "of null" not in line]
    assert r.returncode == 0 and not warnings, (errors[-25:], warnings[:3])
