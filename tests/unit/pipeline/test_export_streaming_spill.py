"""Streaming delivery spill and streaming quality-report equivalences."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from omnicrawler.core.config import AppConfig
from omnicrawler.pipeline import exporters
from omnicrawler.pipeline.exporters import _export_delivery
from omnicrawler.quality.quality_report import build_quality_report
from omnicrawler.state import StateStore


def _config(tmp_path: Path) -> AppConfig:
    return AppConfig(tmp_path / "task.yaml", tmp_path, {
        "project": {"name": "spill", "workspace": str(tmp_path)},
        "outputs": {"csv": True, "jsonl": True, "xlsx": False},
    }, tmp_path)


def test_streaming_quality_report_matches_materialized_small_sample(tmp_path):
    config = _config(tmp_path)
    with StateStore(tmp_path / "state.sqlite3") as state:
        run = state.start_run("spill", "task.yaml")
        with state.conn:
            for i in range(3):
                data = {"name": f"item {i}", "email": f"a{i}@example.invalid" if i == 1 else ""}
                evidence = {"_quality": {"score": 0.5 + i / 10, "assessment": "ok",
                                         "review_required": i == 2, "near_duplicate": False,
                                         "dedup_compared": False}}
                state.conn.execute(
                    "INSERT INTO records(record_id,run_id,request_fingerprint,source_url,record_type,"
                    "data_json,evidence_json,created_at) VALUES(?,?,?,?,?,?,?,?)",
                    (f"r{i}", run, f"fp{i}", "https://example.invalid/" + str(i), "item",
                     json.dumps(data), json.dumps(evidence), "2026-01-01T00:00:00Z"),
                )
        plain = build_quality_report(config, state, run, output_dir=tmp_path / "plain")
        streamed = build_quality_report(config, state, run, output_dir=tmp_path / "streamed", streaming=True)
    for key in ("project", "run_id", "records", "skipped_malformed", "average_quality_score",
                "scored_records", "review_required", "near_duplicates", "dedup_compared",
                "dedup_pair_checks", "entities_resolved", "semantic_changes",
                "semantic_changes_baseline", "fields", "semantic_drift", "pii_candidates"):
        assert streamed[key] == plain[key], key
    assert streamed["pii_candidates"]["email"] == 1


def test_large_default_delivery_replays_spill_and_removes_it(tmp_path):
    config = _config(tmp_path)
    count = 5200
    with StateStore(tmp_path / "state.sqlite3") as state:
        run = state.start_run("spill", "task.yaml")
        def payloads():
            for i in range(count):
                data = {"n": i, "text": "x" * 16}
                if i == 0:
                    data["wide"] = "W" * 50_000
                if i == count - 1:
                    data["late_new"] = "shown"
                yield (f"r{i:05d}", run, f"fp{i}", f"https://example.invalid/{i}", "item",
                       json.dumps(data), json.dumps({"_quality": {"score": 1.0}}),
                       "2026-01-01T00:00:00Z")
        with state.conn:
            state.conn.executemany(
                "INSERT INTO records(record_id,run_id,request_fingerprint,source_url,record_type,"
                "data_json,evidence_json,created_at) VALUES(?,?,?,?,?,?,?,?)", payloads(),
            )
        result = _export_delivery(config, state, run)
    assert result["records"] == count and result["quality"]["records"] == count
    assert not list((tmp_path / "output").glob(".delivery-records-*"))
    with open(result["files"]["jsonl"], encoding="utf-8") as lines:
        saved = [json.loads(line) for line in lines]
    assert len(saved) == count and saved[-1]["data"]["late_new"] == "shown"
    assert "wide" in saved[0]["data"]
    assert Path(result["files"]["quality_report_json"]).is_file()


def test_failed_streaming_export_closes_spill_and_preserves_old_delivery(tmp_path, monkeypatch):
    config = _config(tmp_path)
    count = 5100
    with StateStore(tmp_path / "state.sqlite3") as state:
        run = state.start_run("spill", "task.yaml")
        def rows(extra: int):
            return (
                (f"r{i:05d}", run, f"fp{i}", f"https://example.invalid/{i}", "item",
                 json.dumps({"n": i, "text": "x" * 16}), json.dumps({"_quality": {"score": 1.0}}),
                 "2026-01-01T00:00:00Z") for i in range(count + extra)
            )
        with state.conn:
            state.conn.executemany(
                "INSERT INTO records(record_id,run_id,request_fingerprint,source_url,record_type,"
                "data_json,evidence_json,created_at) VALUES(?,?,?,?,?,?,?,?)", rows(0),
            )
        _export_delivery(config, state, run)
        out = tmp_path / "output"
        before = {p.name: p.read_bytes() for p in out.iterdir() if p.is_file()}
        with state.conn:
            state.conn.execute(
                "INSERT INTO records(record_id,run_id,request_fingerprint,source_url,record_type,"
                "data_json,evidence_json,created_at) VALUES(?,?,?,?,?,?,?,?)",
                ("after-old", run, "fp-new", "https://example.invalid/new", "item",
                 json.dumps({"n": count}), "{}", "2026-01-01T00:00:01Z"),
            )
        original = exporters._write_rows
        def failing_write_rows(handle, headers, source):
            def failing_source():
                for index, row in enumerate(source):
                    if index == 10:
                        raise OSError(28, "simulated no space left")
                    yield row
            return original(handle, headers, failing_source())
        monkeypatch.setattr(exporters, "_write_rows", failing_write_rows)
        with pytest.raises(OSError):
            _export_delivery(config, state, run)
    assert {p.name: p.read_bytes() for p in out.iterdir() if p.is_file()} == before
    assert not list(out.glob(".delivery-*"))


def test_cleanup_stale_delivery_stages_removes_only_dead_owners(tmp_path: Path):
    from omnicrawler.pipeline import exporters as module
    stale = tmp_path / ".delivery-stale"
    live = tmp_path / ".delivery-live"
    stale.mkdir()
    live.mkdir()
    (stale / ".owner.pid").write_text("999999", encoding="utf-8")
    import os
    (live / ".owner.pid").write_text(str(os.getpid()), encoding="utf-8")
    module._cleanup_stale_delivery_stages(tmp_path)
    assert not stale.exists() and live.exists()
