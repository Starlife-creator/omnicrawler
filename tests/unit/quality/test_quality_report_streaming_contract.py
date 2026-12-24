"""Streaming quality reports avoid loading all payloads for a configured first run."""
from __future__ import annotations

import json
from pathlib import Path

from omnicrawler.core.config import AppConfig
from omnicrawler.core.models import CrawlRequest, ExtractedRecord, FetchResult
from omnicrawler.quality.quality_report import build_quality_report
from omnicrawler.quality.semantic_changes import DRIFT_MIN_RECORDS
from omnicrawler.state import StateStore


def test_streaming_quality_with_fields_contract_equals_plain_for_first_run(tmp_path: Path):
    config = AppConfig(tmp_path / "task.yaml", tmp_path, {
        "project": {"name": "contract", "workspace": str(tmp_path)},
        "extract": {"fields": {"amount": {"type": "number"}}},
    }, tmp_path)
    with StateStore(tmp_path / "state.sqlite3") as state:
        run = state.start_run("contract", "task.yaml")
        with state.conn:
            state.conn.executemany(
                "INSERT INTO records(record_id,run_id,request_fingerprint,source_url,record_type,"
                "data_json,evidence_json,created_at) VALUES(?,?,?,?,?,?,?,?)",
                [(f"r{i}", run, f"fp{i}", f"https://example.invalid/{i}", "item",
                  json.dumps({"amount": i}), "{}", "2026-01-01T00:00:00Z") for i in range(80)],
            )
        plain = build_quality_report(config, state, run, output_dir=tmp_path / "plain")
        streamed = build_quality_report(config, state, run, output_dir=tmp_path / "streamed", streaming=True)
    assert plain["semantic_drift"] == streamed["semantic_drift"] == {"status": "scope_unavailable", "findings": []}
    assert plain["records"] == streamed["records"] == 80


def _seed_drift_run(state: StateStore, config: AppConfig, amount: int) -> str:
    run_id = state.start_run(config.project_name, str(config.path), task_id="drift")
    state.save_checkpoint(run_id, "setup", "setup", {"comparison_scope": "amount-schema"})
    request = CrawlRequest("https://example.test/items")
    response = FetchResult(request, request.url, 200, {}, str(amount).encode(), 0)
    records = [
        ExtractedRecord(request.url, "item", {"amount": amount, "score": amount * 10, "id": index})
        for index in range(DRIFT_MIN_RECORDS + 1)
    ]
    assert state.save_response(run_id, response, None)
    state.save_records(run_id, request, records)
    state.save_record_observation(run_id, response, records)
    state.finish_run(run_id, "succeeded", {})
    return run_id


def test_streaming_quality_with_fields_contract_matches_plain_baseline_drift(tmp_path: Path):
    config = AppConfig(tmp_path / "task.yaml", tmp_path, {
        "project": {"name": "drift", "workspace": str(tmp_path)},
        "extract": {"fields": {"amount": {"type": "number"}, "score": {"type": "number"}}},
    }, tmp_path)
    with StateStore(tmp_path / "state.sqlite3") as state:
        _seed_drift_run(state, config, 1)
        current = _seed_drift_run(state, config, 100)
        plain = build_quality_report(config, state, current, output_dir=tmp_path / "plain2")
        streamed = build_quality_report(config, state, current, output_dir=tmp_path / "streamed2", streaming=True)
    assert plain["semantic_drift"] == streamed["semantic_drift"]
    assert plain["semantic_drift"]["status"] == "compared"
    assert [item["kind"] for item in streamed["semantic_drift"]["findings"]] == ["magnitude", "magnitude"]
