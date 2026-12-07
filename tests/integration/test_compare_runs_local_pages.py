"""Compare a real mixed incremental run, including pages not delivered again."""
from __future__ import annotations

import json
from pathlib import Path

from omnicrawler.cli import main
from omnicrawler.services.application_service import ApplicationService


def test_local_run_reports_missing_configured_processor(tmp_path: Path) -> None:
    (tmp_path / "input.json").write_text('[{"id":1}]', encoding="utf-8")
    config = tmp_path / "task.yaml"
    config.write_text(json.dumps({
        "project": {"name": "Missing processor", "root": ".", "workspace": "work"},
        "source": {"kind": "file", "local_files": ["input.json"]},
        "crawl": {"max_pages": 1, "concurrency": 1},
        "extract": {"mode": "plugin-that-is-not-enabled"},
        "outputs": {"jsonl": True, "csv": False, "xlsx": False},
    }), encoding="utf-8")
    result = ApplicationService(config).run()
    assert (result["status"], result["errors"], result["records"]) == ("failed", 1, 0)
    report = tmp_path / "work" / "output" / "error_center.json"
    assert "plugin-that-is-not-enabled" in report.read_text(encoding="utf-8")


def test_compare_runs_does_not_remove_then_readd_unchanged_local_page(tmp_path: Path) -> None:
    changed = tmp_path / "changed.json"
    unchanged = tmp_path / "constant.json"
    changed.write_text(json.dumps([{"id": "edited", "amount": 10}, {"id": "gone", "amount": 20}]), encoding="utf-8")
    unchanged.write_text(json.dumps([{"id": "constant", "amount": 30}]), encoding="utf-8")
    config = tmp_path / "task.yaml"
    config.write_text(json.dumps({
        "project": {"name": "compare", "task_id": "local-pages", "workspace": "work"},
        "source": {"kind": "file", "local_files": [changed.name, unchanged.name]},
        "crawl": {"concurrency": 1, "max_depth": 0, "max_pages": 10},
        "extract": {"mode": "json", "item_path": "$[*]", "fields": {
            "id": {"path": "id"}, "amount": {"path": "amount"},
        }},
        "updates": {"enabled": True, "revisit_completed": True},
        "outputs": {"jsonl": True, "csv": False, "xlsx": False},
    }), encoding="utf-8")

    service = ApplicationService(config)
    initial = service.run()
    changed.write_text(json.dumps([{"id": "edited", "amount": 12}]), encoding="utf-8")
    mixed = service.run()
    unchanged_cycle = service.run()
    # Delivery remains incremental, including an intentionally empty third delivery.
    assert [(run["status"], run["records"]) for run in (initial, mixed, unchanged_cycle)] == [
        ("succeeded", 3), ("succeeded", 1), ("succeeded", 0),
    ]

    output = tmp_path / "comparison.json"
    main(["compare-runs", "-c", str(config), initial["run_id"], mixed["run_id"], "-o", str(output)])
    first = json.loads(output.read_text(encoding="utf-8"))
    assert first["deletion_confirmation_reasons"] == []
    assert [(item["change_type"], (item["after"] or item["before"])["id"], item["confirmed"])
            for item in first["changes"]] == [("modified", "edited", True), ("removed", "gone", True)]
    assert first["changes"][0]["before"]["amount"] == 10 and first["changes"][0]["after"]["amount"] == 12

    main(["compare-runs", "-c", str(config), mixed["run_id"], unchanged_cycle["run_id"], "-o", str(output)])
    second = json.loads(output.read_text(encoding="utf-8"))
    assert second["changes"] == []


def test_repeated_sku_with_equivalent_json_numbers_survives_collection_and_comparison(tmp_path: Path) -> None:
    catalog = tmp_path / "catalog.json"
    config = tmp_path / "task.yaml"
    config.write_text(json.dumps({
        "project": {"name": "Catalog", "task_id": "same-sku", "workspace": "work"},
        "source": {"kind": "file", "local_files": [catalog.name]},
        "extract": {"mode": "json", "item_path": "$[*]", "fields": {
            "sku": {"path": "sku"}, "price": {"path": "price"},
        }},
        "updates": {"enabled": True, "revisit_completed": True, "identity_fields": ["sku"]},
        "outputs": {"jsonl": True, "csv": False, "xlsx": False},
    }), encoding="utf-8")
    service = ApplicationService(config)
    runs = []
    for prices in ([100], [100, 100.0], [101.0, 101]):
        catalog.write_text(json.dumps([{"sku": "A", "price": price} for price in prices]), encoding="utf-8")
        run = service.run()
        assert (run["status"], run["errors"], run["records"]) == ("succeeded", 0, len(prices))
        runs.append(run["run_id"])

    output = tmp_path / "diff.json"
    main(["compare-runs", "-c", str(config), runs[0], runs[1], "-o", str(output)])
    assert json.loads(output.read_text(encoding="utf-8"))["changes"] == []
    main(["compare-runs", "-c", str(config), runs[1], runs[2], "-o", str(output)])
    change, = json.loads(output.read_text(encoding="utf-8"))["changes"]
    assert (change["change_type"], change["modified_fields"], change["confirmed"]) == ("modified", ["price"], True)
    assert (change["before"]["price"], change["after"]["price"]) == (100, 101)
