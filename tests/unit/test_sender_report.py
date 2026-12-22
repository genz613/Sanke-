"""Sender Report prototype: raw date-wise values, latest status, summary, filters, sorting and export. Synthetic data."""

import csv
import subprocess
import sys
from pathlib import Path

from desktop import sender_report
from desktop.sender_report_prototype import synthetic_campaigns

RECORDS = [
    {"email": "sender002@example.test", "group": 1, "results": {"2026-12-01": "12", "2026-12-02": "BLOCKED"}},
    {"email": "sender001@example.test", "group": 1, "results": {"2026-12-01": "NEED_VERIFICATION", "2026-12-03": "0"}},
    {"email": "sender003@example.test", "group": 2, "results": {"2026-12-02": "LIMIT_REACHED"}},
    {"email": "sender004@example.test", "group": 2, "results": {"2026-12-03": "FAILED"}},
    {"email": "sender005@example.test", "group": 3, "results": {}},
]


def test_raw_values_by_date_and_latest_status():
    r = sender_report.build(RECORDS)
    assert r["dates"] == ["2026-12-01", "2026-12-02", "2026-12-03"]
    first = r["rows"][0]
    assert first["email"] == "sender001@example.test" and first["values"] == ["NEED_VERIFICATION", "", "0"]
    assert first["status"] == "completed"                                  # latest value is a number, shown as-is
    assert {x["email"]: x["status"] for x in r["rows"]} == {
        "sender001@example.test": "completed", "sender002@example.test": "blocked",
        "sender003@example.test": "limit_reached", "sender004@example.test": "failed",
        "sender005@example.test": "unavailable"}
    assert r["summary"] == {"total": 5, "completed": 1, "blocked": 1, "verification": 0, "limit_reached": 1,
                            "failed": 1, "unavailable": 1, "other": 0}


def test_date_range_changes_columns_and_latest_status():
    r = sender_report.build(RECORDS, date_from="2026-12-01", date_to="2026-12-01")
    assert r["dates"] == ["2026-12-01"]
    st = {x["email"]: x["status"] for x in r["rows"]}
    assert st["sender001@example.test"] == "verification" and st["sender002@example.test"] == "completed"
    assert st["sender003@example.test"] == "unavailable"                   # no record in range: not invented


def test_search_status_filter_and_sorting():
    assert [x["email"] for x in sender_report.build(RECORDS, search="002")["rows"]] == ["sender002@example.test"]
    assert [x["email"] for x in sender_report.build(RECORDS, status="failed")["rows"]] == ["sender004@example.test"]
    assert sender_report.build(RECORDS, status="failed")["summary"]["total"] == 5   # summary stays campaign-wide
    by_status = [x["status"] for x in sender_report.build(RECORDS, sort="status")["rows"]]
    assert by_status == sorted(by_status)


def test_export_is_excel_compatible_and_has_no_password(tmp_path):
    report = sender_report.build(RECORDS)
    path = tmp_path / "report.csv"
    assert sender_report.export_csv(report, path) == 5
    raw = path.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")                                 # BOM so Excel reads UTF-8
    rows = list(csv.reader(raw.decode("utf-8-sig").splitlines()))
    assert rows[0] == ["Email", "Latest status", "2026-12-01", "2026-12-02", "2026-12-03"]
    assert rows[1] == ["sender001@example.test", "completed", "NEED_VERIFICATION", "", "0"]
    assert "password" not in raw.decode("utf-8-sig").lower()


def test_generated_campaigns_are_synthetic_and_include_missing_history():
    camps = synthetic_campaigns()
    emails = [r["email"] for recs in camps.values() for r in recs]
    assert all(e.endswith("@example.test") for e in emails) and len(set(emails)) == len(emails)
    assert sender_report.build(camps["Synthetic A"])["summary"]["unavailable"] >= 2
    assert all("password" not in r for recs in camps.values() for r in recs)
    report = sender_report.build(camps["Synthetic A"])
    assert all("password" not in row for row in report["rows"])        # never reaches the report or export


def test_prototype_page_loads_filters_and_exports(tmp_path):
    from tests.unit.qml_smoke import _CODE
    out = (tmp_path / "x.csv").as_posix()
    code = _CODE.format(setup=("from desktop.sender_report_prototype import SenderReportBridge, create_engine, synthetic_campaigns\n"
                               "data = synthetic_campaigns(); data['Synthetic A'][0]['password'] = 'demo-pass-marker'; bridge = SenderReportBridge(data)"),
                        probe=("assert len(bridge.rows) == 26 and len(bridge.columns) == 2 + len(bridge.dates)\n"
                               "assert all('password' not in r for r in bridge.rows)\n"
                               "assert not hasattr(bridge, 'revealPasswords')\n"
                               "bridge.setStatus('blocked'); QTest.qWait(100)\n"
                               "assert all(r['status'] == 'blocked' for r in bridge.rows)\n"
                               "bridge.setStatus('all'); bridge.setSearch('sender003'); QTest.qWait(100)\n"
                               "assert [r['email'] for r in bridge.rows] == ['sender003@example.test']\n"
                               "d = bridge.allDates; bridge.setRange(d[1], d[2]); QTest.qWait(100)\n"
                               "assert bridge.dates == d[1:3]\n"
                               f"bridge.export({out!r}); assert 'Exported 1 sender' in bridge.message, bridge.message\n"
                               "bridge.setSearch(''); bridge.setCampaign('Synthetic B'); QTest.qWait(100); assert len(bridge.rows) == 18\n"))
    r = subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).resolve().parents[2],
                       capture_output=True, text=True, timeout=120)
    warnings = [line for line in r.stderr.splitlines() if line.startswith("QML:")]
    errors = [line for line in r.stderr.splitlines() if "of null" not in line]
    assert r.returncode == 0 and not warnings, (errors[-15:], warnings[:3])
    exported = (tmp_path / "x.csv").read_text(encoding="utf-8-sig")
    assert "demo-pass" not in exported and "password" not in exported.lower()
