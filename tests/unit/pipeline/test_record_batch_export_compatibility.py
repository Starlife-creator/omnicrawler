"""Mixed ordinary and opt-in runs must keep their original export boundaries."""
from __future__ import annotations

import json

import pytest

from omnicrawler.core.config import load_config
from omnicrawler.core.models import CrawlRequest, ExtractedRecord, FetchResult
from omnicrawler.pipeline_ops.record_batch_delivery import (
    batch_input_manifest,
    checked_batch_export,
    seal_batch_delivery,
)
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.state import StateStore


def _config(tmp_path, *, batch):
    source = tmp_path / "input.txt"
    source.write_text("synthetic", encoding="utf-8")
    config = {
        "project": {"name": "mixed-export", "workspace": "work"},
        "source": {"kind": "file", "local_files": [source.name]},
    }
    if batch:
        config["extract"] = {"mode": "row-producer", "plugin_batch": {
            "version": 1, "producer": "row-producer", "dataset": "rows",
        }}
    task = tmp_path / f"task-{batch}.json"
    task.write_text(json.dumps(config), encoding="utf-8")
    return load_config(task)


def test_completed_batch_does_not_permanently_block_ordinary_cumulative_export(tmp_path):
    off, on = _config(tmp_path, batch=False), _config(tmp_path, batch=True)
    with StateStore(tmp_path / "state.sqlite3") as state:
        ordinary = state.start_run("mixed", "task.json")
        state.finish_run(ordinary, "succeeded", {})
        batch = state.start_run("mixed", "task.json")
        state.save_checkpoint(batch, "projected_records", "plugin-v1:input1", {"record_ids": ["id"]})
        state.save_checkpoint(batch, "plugin_batch_delivery", "required", {}, status="succeeded")
        state.finish_run(batch, "succeeded", {})

        assert checked_batch_export(off, state, None) is None
        assert checked_batch_export(on, state, ordinary) == ordinary
        assert checked_batch_export(on, state, None) == batch
        assert checked_batch_export(off, state, batch) == batch


def test_configuration_change_cannot_export_an_incomplete_batch(tmp_path):
    off, on = _config(tmp_path, batch=False), _config(tmp_path, batch=True)
    with StateStore(tmp_path / "state.sqlite3") as state:
        ordinary = state.start_run("mixed", "task.json")
        state.finish_run(ordinary, "succeeded", {})
        batch = state.start_run("mixed", "task.json")
        state.save_checkpoint(batch, "plugin_batch_delivery", "required", {}, status="pending")
        assert checked_batch_export(off, state, ordinary) == ordinary
        assert checked_batch_export(on, state, ordinary) == ordinary
        for cfg, selected in ((off, batch), (off, None), (on, batch), (on, None)):
            with pytest.raises(ValueError):
                checked_batch_export(cfg, state, selected)



@pytest.mark.parametrize("mode", ["resume", "retry_failed"])
def test_partial_run_modes_do_not_create_a_batch_run(tmp_path, mode):
    app = ApplicationService(_config(tmp_path, batch=True).path)
    with pytest.raises(ValueError, match="断点续跑"):
        app.run(**{mode: True})
    with StateStore(tmp_path / "work/state.sqlite3") as state:
        assert state.latest_run() is None


def test_seal_uses_selected_fingerprints_not_receipt_count_or_old_frontier(tmp_path):
    cfg = _config(tmp_path, batch=True)
    wanted = CrawlRequest("file:///wanted")
    other = CrawlRequest("file:///other")

    def observe(state, run, request):
        state.save_response(run, FetchResult(request, request.url, 200, {}, b"synthetic", 0), None)
        state.save_records(run, request, [ExtractedRecord(request.url, "item", {"id": "accepted"})])
        record_id = state.rows("SELECT record_id FROM records WHERE run_id=? AND request_fingerprint=?",
                               (run, request.fingerprint))[0]["record_id"]
        state.save_checkpoint(run, "projected_records", "plugin-v1:" + request.fingerprint,
                              {"request_fingerprint": request.fingerprint, "record_ids": [record_id]})

    with StateStore(tmp_path / "state.sqlite3") as state:
        state.enqueue(other)  # old project-wide queue entry isn't part of this full input set
        good = state.start_run("mixed", "task.json")
        state.save_checkpoint(good, "plugin_batch_inputs", "selection", batch_input_manifest([wanted.fingerprint]))
        observe(state, good, wanted)
        seal_batch_delivery(cfg, state, good, "succeeded")
        assert state.checkpoint(good, "plugin_batch_delivery", "required")["status"] == "succeeded"

        bad = state.start_run("mixed", "task.json")
        state.save_checkpoint(bad, "plugin_batch_inputs", "selection", batch_input_manifest([wanted.fingerprint]))
        observe(state, bad, other)
        with pytest.raises(ValueError, match="已保留旧导出"):
            seal_batch_delivery(cfg, state, bad, "succeeded")
        assert state.checkpoint(bad, "plugin_batch_delivery", "required")["status"] == "failed"
