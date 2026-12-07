"""The SDK's editable field selection must reach the configuration that actually runs."""

from __future__ import annotations

import json
from pathlib import Path

import yaml

from omnicrawler import sdk


def test_edited_ir_fields_drive_the_offline_export(tmp_path: Path) -> None:
    workspace = tmp_path / "work"
    (tmp_path / "input.json").write_text(
        json.dumps({"items": [{"label": "current", "old_label": "obsolete", "archive_tag": "old column"}]}),
        encoding="utf-8",
    )
    original = {
        "config_version": 5,
        "project": {"name": "edited fields", "workspace": str(workspace)},
        "source": {"kind": "file", "local_files": ["input.json"]},
        "crawl": {"max_pages": 1, "max_depth": 0, "concurrency": 1},
        "extract": {
            "mode": "json", "item_path": "$.items[*]", "enrich": False,
            "fields": {"title": {"paths": ["old_label"]}, "archive_tag": {"path": "archive_tag"}},
        },
        "outputs": {"jsonl": True, "csv": False, "xlsx": False},
    }
    ir = sdk.TaskIR.from_mapping(sdk.TaskIR.from_config(original).to_mapping())
    del ir.fields["archive_tag"]
    ir.fields["title"] = {"path": "label"}  # The old paths list must not take precedence.
    plan = sdk.compile_task_plan(ir)
    task = tmp_path / "edited.yaml"
    task.write_text(yaml.safe_dump(plan.config, allow_unicode=True), encoding="utf-8")
    result = sdk.run(task)
    assert result["status"] == "succeeded" and result["export"]["records"] == 1
    row = json.loads((workspace / "output" / "records.jsonl").read_text(encoding="utf-8"))
    assert row["data"] == {"title": "current"}
    assert plan.config["extract"]["fields"] == plan.ir["fields"] == {"title": {"path": "label"}}


def test_ir_round_trip_keeps_other_options_and_separately_supplied_base_fields() -> None:
    original = {
        "extract": {"future_option": {"retain": True}, "fields": {"title": {"path": "label"}}},
        "x-future": {"value": 42},
    }
    base = {"extract": {"fields": {"id": {"path": "id"}}, "enrich": False}}
    ir = sdk.TaskIR.from_config(original)
    assert ir.to_config(base)["extract"] == {
        "enrich": False, "future_option": {"retain": True},
        "fields": {"id": {"path": "id"}, "title": {"path": "label"}},
    }
    augmented = ir.merge_fragment({"fields": {"year": {"path": "year"}}})
    assert set(augmented.to_config()["extract"]["fields"]) == {"year", "title"}

    ir.fields.clear()
    rebuilt = ir.to_config()
    assert rebuilt["extract"] == {"future_option": {"retain": True}, "fields": {}}
    assert rebuilt["x-future"] == {"value": 42}
    assert ir.to_config(base)["extract"]["fields"] == {"id": {"path": "id"}}
    assert original["extract"] == {"future_option": {"retain": True}, "fields": {"title": {"path": "label"}}}
