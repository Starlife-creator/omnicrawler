"""Stop a confirmed local CSV/JSONL export during staged record projection."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from omnicrawler.core.config import load_config
from omnicrawler.pipeline import Pipeline, exporters


def test_owned_stage_stop_precedes_full_projection_and_reports(tmp_path: Path, monkeypatch) -> None:
    task = tmp_path / "task.json"
    source = tmp_path / "input.json"
    task.write_text(json.dumps({
        "project": {"name": "owned-projection-stop", "workspace": "work"},
        "source": {"kind": "file", "local_files": [source.name]},
        "extract": {"mode": "json", "item_path": "$[*]", "fields": {"id": {"path": "id"}}},
        "outputs": {"csv": True, "jsonl": True, "xlsx": False,
                    "verify_records_csv": True, "verify_jsonl": True},
        "ai": {"mode": "disabled"},
        "updates": {"enabled": False},
        "plugins": {"paths": [], "enabled_market_plugins": []},
        "egress": {"enabled": False},
        "resources": {"maximum_workspace_bytes": 32 * 1024 * 1024},
    }), encoding="utf-8")
    source.write_text('[{"id":"old-A"}]', encoding="utf-8")
    config = load_config(task)
    with Pipeline(config) as first:
        old = first.run()
        old_id = old["run_id"]
        own_key = f"{old_id}:export:default"
        commit = first.state.export_commit(own_key)
        checkpoint = first.state.checkpoint(old_id, "export_input", own_key)
        assert old["status"] == "succeeded" and commit["status"] == checkpoint["status"] == "succeeded"
    assert old["export"]["delivery"]["jsonl_readback"] == {"status": "matched", "records": 1}
    assert old["export"]["delivery"]["records_csv_readback"] == {"status": "matched", "records": 1}
    held = {
        path: (path.read_bytes(), path.stat().st_mtime_ns)
        for name in old["export"]["files"].values()
        for path in [Path(name)]
    }
    source.write_text(json.dumps([{"id": f"new-{i:03}"} for i in range(257)]), encoding="utf-8")
    original = exporters._project_delivery_record
    seen = 0
    with Pipeline(config) as second:
        def stop_after_first(*args, **kwargs):
            nonlocal seen
            projection = original(*args, **kwargs)
            seen += 1
            if seen == 1:
                generation = second.run_control.read()["generation"]
                stopped = second.run_control.request_stop()
                assert stopped["generation"] == generation and stopped["stop_requested"] is True
            return projection

        def unexpected(*args, **kwargs):
            pytest.fail("continued to full delivery reports or publication after a staged stop")

        monkeypatch.setattr(exporters, "_project_delivery_record", stop_after_first)
        monkeypatch.setattr(exporters, "build_quality_report", unexpected)
        monkeypatch.setattr(exporters, "_publish_delivery", unexpected)
        current = second.run()
        run_id = current["run_id"]
        assert run_id != old_id and seen == 256
        assert second.state.stats(run_id)["records"] == 257
        assert current["status"] == "cancelled" and second.state.latest_run()["status"] == "cancelled"
        assert current["export"]["delivery_outcome"] == {"status": "not_published", "reason": "cancelled"}
        assert not current["export"].get("files")
        assert second.state.export_receipt_status(f"{run_id}:export:default") != "succeeded"
        assert second.state.checkpoint(run_id, "export_input", f"{run_id}:export:default") is None
        assert second.state.export_commit(own_key) == commit
        assert second.state.checkpoint(old_id, "export_input", own_key) == checkpoint
    assert all((p.read_bytes(), p.stat().st_mtime_ns) == expected for p, expected in held.items())
    assert not list((config.workspace / "output").glob(".delivery-*"))
