"""Extraction buckets and attempt denominators are read from the actual run."""
from __future__ import annotations

from omnicrawler.core.config import AppConfig
from omnicrawler.services.workflow_diagnostics import read_runtime
from omnicrawler.state import StateStore


def test_plugin_filtered_empty_and_no_response_attempts_are_counted(tmp_path):
    config = AppConfig(tmp_path / "task.yaml", tmp_path,
                       {"project": {"name": "buckets", "task_id": "buckets", "workspace": str(tmp_path)}}, tmp_path)
    with StateStore(tmp_path / "state.sqlite3") as state:
        run_id = state.start_run("buckets", str(config.path), task_id="buckets")
        for index, payload in enumerate((
            {"records": 1},
            {"records": 0, "collection_state": "plugin_empty"},
            {"records": 0, "collection_state": "filtered_empty"},
            {"records": 0, "collection_state": "confirmed_empty"},
            {"records": 0, "collection_state": "no_match", "extraction_diagnostic": {"reason": "no_candidate_blocks"}},
        ), 1):
            state.save_checkpoint(run_id, "extract", f"step:e{index}", payload, status="succeeded")
        state.save_checkpoint(run_id, "fetch", "step:f1", {"attempts": 2}, status="failed")
        state.save_checkpoint(run_id, "fetch", "step:f2", {"attempts": 1, "response_bytes": 5}, status="succeeded")
        state.finish_run(run_id, "succeeded", {"records": 1, "responses": 0})
    report = read_runtime(config, run_id=run_id)
    extract = next(stage for stage in report["stages"] if stage["stage"] == "extract")
    assert extract["extraction_summary"] == {
        "observed_steps": 5, "with_records": 1, "confirmed_empty": 1, "plugin_empty": 1,
        "filtered_empty": 1, "no_match": 1, "failed": 0, "running": 0, "unknown": 0,
        "no_match_reasons": {"no_candidate_blocks": 1},
    }
    assert report["denominators"] == {"entities": 0, "attempts": 3, "delivered": None}


def test_observed_step_persists_filtered_plugin_empty_and_attempts(tmp_path):
    config = AppConfig(tmp_path / "task.yaml", tmp_path,
                       {"project": {"name": "buckets", "task_id": "buckets-write", "workspace": str(tmp_path)}}, tmp_path)
    with StateStore(tmp_path / "state.sqlite3") as state:
        run_id = state.start_run("buckets", str(config.path), task_id="buckets-write")
        with state.observed_step(run_id, "extract", "filtered") as summary:
            summary.update(records=0, raw_records=1, filtered_out=1, collection_state="filtered_empty")
        with state.observed_step(run_id, "extract", "plugin") as summary:
            summary.update(records=0, collection_state="plugin_empty")
        with state.observed_step(run_id, "fetch", "attempt") as summary:
            summary.update(attempts=2)
        state.finish_run(run_id, "succeeded", {"records": 0, "responses": 0})
    report = read_runtime(config, run_id=run_id)
    extract = next(stage for stage in report["stages"] if stage["stage"] == "extract")
    assert extract["extraction_summary"]["filtered_empty"] == 1
    assert extract["extraction_summary"]["plugin_empty"] == 1
    assert report["denominators"]["attempts"] == 2
