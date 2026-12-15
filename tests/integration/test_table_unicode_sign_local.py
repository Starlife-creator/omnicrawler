"""Local CLI fence for a leading Unicode minus in numeric table assessment."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from omnicrawler.cli import main


def test_local_table_unicode_minus_preserves_data_and_checks_bad_cell(tmp_path: Path, capsys):
    body = (
        '<!doctype html><meta charset="utf-8">'
        '<table id="unrelated"><tr><th>Period</th><th>Rate</th></tr>'
        '<tr><td>ignore</td><td>99</td></tr></table>'
        '<table id="scoped"><thead><tr><th>Period</th><th>Rate</th></tr></thead><tbody>'
        '<tr><td>P0</td><td>−0.3</td></tr>'
        '<tr><td>P1</td><td>1.00</td></tr>'
        '<tr><td>P2</td><td>—</td></tr>'
        '</tbody></table>'
    ).encode()
    material = tmp_path / "frozen.html"
    material.write_bytes(body)
    config = tmp_path / "task.json"
    config.write_text(json.dumps({
        "project": {"name": "local", "root": ".", "workspace": "work"},
        "source": {"kind": "file", "local_files": [material.name]},
        "egress": {"enabled": False},
        "ai": {"mode": "disabled"},
        "updates": {"enabled": False},
        "quality": {"normalize": {"enabled": False}},
        "extract": {"mode": "table", "table_selector": "#scoped",
                    "fields": {"period": {"column": "Period"}, "rate": {"column": "Rate"}},
                    "review_policy": "contract", "review_low_confidence": False},
        "incremental": {"archive_raw": True},
        "crawl": {"max_pages": 1, "max_requests": 1, "concurrency": 1},
        "outputs": {"jsonl": True, "verify_jsonl": True, "csv": False, "xlsx": False},
    }), encoding="utf-8")
    with pytest.raises(SystemExit) as stop:
        main(["--json", "run", "-c", str(config)])
    assert stop.value.code == 0
    envelope = json.loads(capsys.readouterr().out)
    assert envelope["ok"] is True and envelope["exit_code"] == 0
    workspace = tmp_path / "work"
    raw, = list((workspace / "raw").glob("*.html"))
    assert raw.read_bytes() == material.read_bytes() == body
    records = [json.loads(line) for line in (workspace / "output" / "records.jsonl").read_bytes().splitlines()]
    assert [r["data"] for r in records] == [
        {"period": "P0", "rate": "−0.3"}, {"period": "P1", "rate": "1.00"}, {"period": "P2", "rate": "—"},
    ]
    evidence = [r["evidence"] for r in records]
    assert [item["_table_structure"]["numeric_columns"] for item in evidence] == [["Rate"]] * 3
    reports = [item["_quality"]["table_fidelity"] for item in evidence]
    assert [report["checks"]["numeric"]["assessed"] for report in reports] == [True, True, True]
    assert [report["checks"]["numeric"]["passed"] for report in reports] == [True, True, False]
    assert [report["review_required"] for report in reports] == [False, False, True]
