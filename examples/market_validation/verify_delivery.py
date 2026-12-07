"""Run synthetic first-run and configuration handoff acceptance examples offline."""

import json
import sys
from copy import deepcopy
from pathlib import Path
from zipfile import ZipFile

import yaml

from omnicrawler.core.config import load_config
from omnicrawler.pipeline_ops.plan_compiler import compile_task_plan, diff_plans
from omnicrawler.pipeline_ops.task_ir import TaskIR
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.services.delivery_bundle import create_bundle, preview_bundle, verify_bundle
from omnicrawler.services.delivery_views import parse_view


def write_config(directory, name, config):
    path = directory / f"{name}.yaml"
    path.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")
    return path


def exported_rows(run):
    output = Path(run["export"]["files"]["jsonl"])
    return [json.loads(line)["data"] for line in output.read_text(encoding="utf-8").splitlines()]


def starter(name, file, mode):
    return {
        "project": {"name": name, "root": ".", "workspace": name},
        "source": {"kind": "file", "local_files": [file]},
        "crawl": {"max_pages": 1, "max_depth": 0, "concurrency": 1},
        "extract": {"mode": mode, "enrich": False},
        "quality": {"normalize": {"enabled": False}},
        "outputs": {"jsonl": True, "csv": False, "xlsx": False},
    }


def verify_first_run(directory):
    (directory / "expanded.html").write_text(
        '<article><h2>Sample</h2><p class="description">Expected detail</p></article>', encoding="utf-8",
    )
    (directory / "compact.html").write_text('<article><h2>Sample</h2></article>', encoding="utf-8")
    config = starter("catalog", "expanded.html", "html")
    config["extract"].update(item_selector="article", fields={
        "title": {"selector": "h2"}, "description": {"selector": ".description"},
    })
    sample_service = ApplicationService(write_config(directory, "preview", config))
    sample = sample_service.sample(pages=1)["sample"]
    assert exported_rows(sample)[0]["description"] == "Expected detail"

    independent = deepcopy(config)
    independent["project"]["workspace"] = "independent"
    independent["source"]["local_files"] = ["compact.html"]
    actual_service = ApplicationService(write_config(directory, "independent", independent))
    actual = actual_service.run()
    row, = exported_rows(actual)
    assert row["title"] == "Sample" and not row.get("description"), row
    print("Independent HTML run produced one row, with description missing")


def verify_private_handoff(directory):
    expected = [{"inventory": {"units": 0}}, {"inventory": {"units": None}}, {}]
    rows = [{"inventory": {"units": 0, "internal_note": "synthetic private text"}},
            {"inventory": {"units": None}}, {"unrelated": "synthetic private text"}]
    (directory / "inventory.json").write_text(json.dumps({"rows": rows}), encoding="utf-8")
    config = starter("inventory", "inventory.json", "json")
    config["extract"]["item_path"] = "$.rows[*]"
    path = write_config(directory, "inventory", config)
    actual = ApplicationService(path).run()
    view = parse_view({"version": 2, "name": "units", "field_paths": [["inventory", "units"]]})
    database = directory / "inventory" / "state.sqlite3"
    bundle = directory / "delivery.zip"
    assert preview_bundle(database, actual["run_id"], view)["rows"] == expected
    create_bundle(database, bundle, actual["run_id"], view=view)
    assert verify_bundle(bundle)["ok"]
    with ZipFile(bundle) as archive:
        delivered = archive.read("records.jsonl")
        assert [json.loads(line) for line in delivered.splitlines()] == expected
        assert b"synthetic private text" not in delivered

    proposals = deepcopy(config)
    proposals["source"]["local_files"] = ["inventory-next.json"]
    proposals["crawl"]["max_pages"] = 2
    baseline = compile_task_plan(TaskIR.from_config(load_config(path).raw))
    proposed = compile_task_plan(TaskIR.from_config(load_config(write_config(directory, "next", proposals)).raw))
    expected_changes = diff_plans(baseline, proposed)
    proposals["extract"]["item_path"] = "$.other_rows[*]"
    drift = compile_task_plan(TaskIR.from_config(load_config(write_config(directory, "drift", proposals)).raw))
    flagged = diff_plans(baseline, drift)
    assert expected_changes and flagged != expected_changes
    assert "item_path" in json.dumps(flagged) and "item_path" not in json.dumps(expected_changes)
    print("JSONL readback preserved zero/null/missing, plan diff detected the extra selector change")


if __name__ == "__main__":
    destination = Path(sys.argv[1]).resolve()
    destination.mkdir(parents=True, exist_ok=False)
    verify_first_run(destination)
    verify_private_handoff(destination)
