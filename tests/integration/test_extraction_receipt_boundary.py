from __future__ import annotations

from hashlib import sha256
from pathlib import Path

import pytest
import yaml

from omnicrawler.core.config import load_config
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.services.getting_started import create_starter
from omnicrawler.services.workflow_diagnostics import read_runtime


@pytest.mark.parametrize("archived", [True, False])
def test_actual_json_extraction_receipt_distinguishes_archive_and_parsed_rows(tmp_path: Path, archived: bool):
    task = create_starter(tmp_path)
    raw = yaml.safe_load(task.read_text(encoding="utf-8"))
    raw["incremental"] = {"archive_raw": archived}
    task.write_text(yaml.safe_dump(raw), encoding="utf-8")
    result = ApplicationService(task).run()
    config = load_config(task)
    report = read_runtime(config, run_id=result["run_id"])
    observed = next(item for item in report["steps"] if item["stage"] == "extract")
    original = (task.parent / "items.json").read_bytes()
    assert observed["input_content_sha256"] == sha256(original).hexdigest()
    assert observed["input_material"] == ("local_archive_written" if archived else "no_local_archive")
    assert observed["records"] == 3
    assert any(step["stage"] == "export" for step in report["steps"])
    assert (config.workspace / "output" / "records.jsonl").is_file()
    assert "items.json" not in str(observed) and "苹果" not in str(observed)


def test_actual_empty_json_contract_reaches_workflow_diagnostics(tmp_path: Path):
    task = create_starter(tmp_path)
    raw = yaml.safe_load(task.read_text(encoding="utf-8"))
    raw["extract"]["processor_options"] = {"collection_contract": {"object_array": True}}
    task.write_text(yaml.safe_dump(raw), encoding="utf-8")
    (task.parent / "items.json").write_text('{"items":[]}', encoding="utf-8")
    run = ApplicationService(task).run()
    report = read_runtime(load_config(task), run_id=run["run_id"])
    extract = next(step for step in report["steps"] if step["stage"] == "extract")
    assert extract["records"] == 0 and extract["collection_state"] == "confirmed_empty"
    summary = next(s for s in report["stages"] if s["stage"] == "extract")["extraction_summary"]
    assert summary["observed_steps"] == summary["confirmed_empty"] == 1
    assert summary["no_match"] == summary["with_records"] == 0
