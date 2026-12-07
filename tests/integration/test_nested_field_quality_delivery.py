"""A present object is not a passing result if one of its required fields is absent."""
from __future__ import annotations

import csv
import json
from pathlib import Path

from omnicrawler.cli import main
from omnicrawler.services.application_service import ApplicationService


def test_nested_required_field_drives_delivery_review_and_facets(tmp_path: Path, capsys) -> None:
    sample = tmp_path / "samples.json"
    sample.write_text(json.dumps([
        {"id": "missing", "measurement": {"unit": "C"}},
        {"id": "zero", "measurement": {"unit": "C", "value": 0}},
    ]), encoding="utf-8")
    config = tmp_path / "task.yaml"
    config.write_text(json.dumps({
        "project": {"name": "Readings", "workspace": "work"},
        "source": {"kind": "file", "local_files": [sample.name]},
        "extract": {"mode": "json", "item_path": "$[*]", "review_policy": "contract", "fields": {
            "id": {"path": "id"},
            "measurement": {"path": "measurement", "type": "object", "required": True, "strict_json": True,
                            "properties": {"unit": {"type": "text"}, "value": {"type": "number", "required": True}}},
        }},
        "outputs": {"jsonl": True, "csv": True, "xlsx": False},
    }), encoding="utf-8")
    outcome = ApplicationService(config).run()
    assert (outcome["status"], outcome["records"]) == ("succeeded", 2)
    output = tmp_path / "work" / "output"
    with (output / "records.jsonl").open(encoding="utf-8") as f:
        records = {record["data"]["id"]: record for record in map(json.loads, f)}
    bad, good = records["missing"], records["zero"]
    assert bad["data"]["measurement"] == {"unit": "C"}  # keep the source observation for review
    assert bad["evidence"]["_quality"]["missing_required"] == ["measurement.value"]
    assert good["evidence"]["_quality"]["dimensions"]["contract"] == "passed"
    assert bad["evidence"]["_quality"]["dimensions"]["contract"] == "failed"
    with (output / "record_quality.csv").open(encoding="utf-8-sig", newline="") as f:
        by_record = {row["record_id"]: row for row in csv.DictReader(f)}
    assert by_record[good["record_id"]]["status"] == "valid"
    assert by_record[bad["record_id"]]["status"] == "review_required"
    assert json.loads(by_record[bad["record_id"]]["missing_required"]) == ["measurement.value"]
    report = json.loads((output / "quality_report.json").read_text(encoding="utf-8"))
    measurement = next(row for row in report["fields"] if row["field_name"] == "measurement")
    assert (report["review_required"], measurement["present"], measurement["valid"]) == (1, 2, 1)
    main(["result-facets", "--json", "-c", str(config), "--run-id", outcome["run_id"], "--status", "review"])
    facets = json.loads(capsys.readouterr().out)
    assert facets["counts"] == {"valid": 1, "review": 1, "unassessed": 0}
    assert facets["record_ids"] == [bad["record_id"]]
