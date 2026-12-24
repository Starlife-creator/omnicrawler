"""Streaming quality reports avoid loading all payloads for a configured first run."""
from __future__ import annotations

import json
from pathlib import Path

from omnicrawler.core.config import AppConfig
from omnicrawler.quality.quality_report import build_quality_report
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
