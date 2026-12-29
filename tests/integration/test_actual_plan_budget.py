from __future__ import annotations

import json
from pathlib import Path

import yaml

from omnicrawler.core.config import load_config
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.services.getting_started import create_starter
from omnicrawler.services.workflow_diagnostics import read_runtime


def test_trial_and_formal_run_tell_original_plan_from_executed_budget(tmp_path: Path):
    task = create_starter(tmp_path)
    raw = yaml.safe_load(task.read_text(encoding="utf-8"))
    raw["crawl"]["max_requests"] = 9
    task.write_text(yaml.safe_dump(raw), encoding="utf-8")
    service = ApplicationService(task)
    plan = service.compile()
    trial = service.sample(pages=1)
    trial_proof = json.loads(Path(trial["acceptance_reference"]).read_bytes())
    assert trial["ok"] and trial_proof["plan_hash"] == plan["plan_hash"]

    executed = trial_proof["sample_execution"]
    assert executed["mode"] == "read_only_trial"
    assert executed["max_pages"] == 1
    assert executed["max_requests"] == 3
    assert executed["plan_hash"] != plan["plan_hash"]
    assert executed["formal_plan_hash"] == plan["plan_hash"]
    assert {"fetch", "decode", "parse", "merge", "validate", "deliver"} <= {
        node["id"] for node in executed["executed_nodes"]
    }
    assert all(node["plan_hash"] == executed["plan_hash"] for node in executed["executed_nodes"])

    result = service.run(max_pages=2)
    report = read_runtime(load_config(task), run_id=result["run_id"])
    assert result["status"] == "succeeded"
    execution = report["execution_plan"]
    assert execution["plan_hash"] == plan["plan_hash"]
    assert execution["plan_version"] == plan["plan_version"]
    assert execution["max_pages"] == 2 and execution["max_requests"] == 9
    assert execution["mode"] == "standard"
    assert execution["nodes"] == [node["id"] for node in plan["nodes"]]
    assert execution["environment_lock"] == plan["environment_lock"]
    assert {"fetch", "decode", "parse", "merge", "validate", "deliver"} <= {
        node["id"] for node in execution["executed_nodes"]
    }
    assert all(node["plan_hash"] == plan["plan_hash"] for node in execution["executed_nodes"])
