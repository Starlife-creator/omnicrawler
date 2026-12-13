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

    result = service.run(max_pages=2)
    report = read_runtime(load_config(task), run_id=result["run_id"])
    assert result["status"] == "succeeded"
    assert report["execution_plan"] == {
        "plan_hash": plan["plan_hash"], "plan_version": plan["plan_version"],
        "max_pages": 2, "max_requests": 9,
        "mode": "standard",
    }
