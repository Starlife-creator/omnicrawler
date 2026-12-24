"""Large runs explicitly skip the expensive derived dependency graph checkpoint."""
from __future__ import annotations

from pathlib import Path

from omnicrawler.services import record_dependencies
from omnicrawler.state import StateStore


def test_large_dependency_index_is_explicitly_skipped_without_building(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(record_dependencies, "_MAX_DEPENDENCY_INDEX_RECORDS", 2)
    def must_not_build(*_args, **_kwargs):
        raise AssertionError("large run must not materialize the dependency graph")
    monkeypatch.setattr(record_dependencies, "record_dependency_report", must_not_build)
    with StateStore(tmp_path / "state.sqlite3") as state:
        run = state.start_run("dep", "fixture")
        with state.conn:
            state.conn.executemany(
                "INSERT INTO records(record_id,run_id,request_fingerprint,source_url,record_type,"
                "data_json,evidence_json,created_at) VALUES(?,?,?,?,?,?,?,?)",
                [(f"r{i}", run, f"fp{i}", "https://example.invalid/", "item",
                  f'{{"i": {i}}}', "{}", "2026-01-01T00:00:00Z") for i in range(2)],
            )
    result = record_dependencies.persist_dependency_index(tmp_path, run)
    assert result == {"run_id": run, "index_sha256": None, "status": "skipped_large",
                      "requires_full_recompute": True}
    with StateStore(tmp_path / "state.sqlite3") as state:
        checkpoint = state.checkpoint(run, record_dependencies._INDEX_STAGE, record_dependencies._INDEX_KEY)
    assert checkpoint is not None and checkpoint["status"] == "skipped"
    payload = checkpoint["payload"]
    assert payload["status"] == "skipped_large" and payload["record_count"] == 2
    assert payload["record_limit"] == 2 and payload["requires_full_recompute"] is True
    assert "edges" not in payload and "dependency_graph" not in payload
