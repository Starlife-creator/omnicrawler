"""An explicit manual export respects a retained ordinary run's settled cancellation."""

import json
from pathlib import Path

import pytest

from omnicrawler.core import credentials
from omnicrawler.core.models import CrawlRequest, ExtractedRecord
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.state import StateStore


def _stamp(paths):
    return {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in paths}


def test_opt_in_manual_export_cannot_publish_persisted_cancelled_rows(tmp_path, monkeypatch):
    def deny_secret(*_args, **_kwargs):
        raise AssertionError("fixture cannot access credentials")

    monkeypatch.setattr(credentials, "get_secret", deny_secret)
    task = tmp_path / "owned-task.json"
    source = tmp_path / "owned-source.json"
    workspace = tmp_path / "work"
    workspace.mkdir()
    source.write_text("[]", encoding="utf-8")
    config = {
        "project": {"name": "owned", "task_id": "owned", "root": ".", "workspace": "work"},
        "source": {"kind": "file", "local_files": [source.name]},
        "extract": {"mode": "json", "item_path": "$[*]", "fields": {"marker": {"path": "marker"}}},
        "outputs": {"jsonl": True, "csv": False, "xlsx": False, "retain_verified_previous": True},
    }

    def save_config():
        task.write_text(json.dumps(config), encoding="utf-8")

    save_config()
    db = workspace / "state.sqlite3"
    with StateStore(db) as state:
        request = CrawlRequest(source.as_uri())
        before_run = state.start_run("owned", str(task), task_id="owned")
        stopped_run = state.start_run("owned", str(task), task_id="owned")
        for run_id, marker in ((before_run, "owned-A"), (stopped_run, "owned-B")):
            assert state.save_records(run_id, request, [
                ExtractedRecord(request.url, "fixture", {"marker": marker}),
            ]) == 1
        state.finish_run(before_run, "succeeded", {"run_id": before_run, "status": "succeeded"})
        settled = {
            "run_id": stopped_run,
            "status": "cancelled",
            "export": {"delivery_outcome": {"status": "not_published", "reason": "cancelled"}},
        }
        state.finish_run(stopped_run, "cancelled", settled)

    before = ApplicationService(task).export(before_run)
    files = tuple(Path(path) for path in before["files"].values())
    jsonl = workspace / "output" / "records.jsonl"
    assert before["records"] == 1 and jsonl in files
    assert b"owned-A" in jsonl.read_bytes() and b"owned-B" not in jsonl.read_bytes()
    old = _stamp(files)

    with pytest.raises(ValueError, match="已取消且未发布"):
        ApplicationService(task).export(stopped_run)
    assert _stamp(files) == old
    with StateStore(db) as state:
        row = state.rows("SELECT status, summary_json FROM runs WHERE run_id=?", (stopped_run,))[0]
        assert row["status"] == "cancelled" and json.loads(row["summary_json"]) == settled

    # Ordinary explicit manual export, including the pre-existing legacy mode, still works.
    assert ApplicationService(task).export(before_run)["records"] == 1
    config["outputs"]["retain_verified_previous"] = False
    save_config()
    assert ApplicationService(task).export(stopped_run)["records"] == 1
    assert b"owned-B" in jsonl.read_bytes() and b"owned-A" not in jsonl.read_bytes()
