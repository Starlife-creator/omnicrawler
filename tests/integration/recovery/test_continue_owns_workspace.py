"""Crash recovery must not claim the queue or controls of a live local run."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from omnicrawler.commands import recovery
from omnicrawler.core.config import load_config
from omnicrawler.pipeline import Pipeline
from omnicrawler.runtime.run_control import RunControl
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.sources.local_files import seed
from omnicrawler.state import StateStore
from tools.child_env import utf8_env


def _project(root: Path) -> Path:
    for name in ("a", "b", "c"):
        (root / f"{name}.html").write_text(f"<h1>{name}</h1>", encoding="utf-8")
    path = root / "task.yaml"
    path.write_text(
        "project: {name: local, workspace: work}\n"
        "source: {kind: file, local_files: [a.html, b.html, c.html]}\n"
        "crawl: {concurrency: 1, max_depth: 0, max_pages: 3}\n"
        "extract: {mode: html, fields: {title: {selector: h1}}}\n"
        "outputs: {jsonl: false, csv: false, xlsx: false}\n",
        encoding="utf-8",
    )
    return path


def test_live_stop_is_not_overridden_by_another_cli_process(tmp_path):
    path = _project(tmp_path)
    service = ApplicationService(path)
    control = RunControl(tmp_path / "work")
    attempts = []

    def stop_then_recover(event, details):
        if event != "crawl_progress" or details["processed"] != 1:
            return
        service.stop()
        before = control.path.read_bytes()
        proc = subprocess.run(
            [sys.executable, "-m", "omnicrawler", "--json", "recovery", "continue", "-c", str(path)],
            cwd=tmp_path, capture_output=True, encoding="utf-8", timeout=30, check=False,
            env=utf8_env({"PYTHONPATH": str(Path(__file__).resolve().parents[3] / "src")}),
        )
        attempts.append((proc.returncode, json.loads(proc.stdout), before, control.path.read_bytes()))

    stopped = service.run(callback=stop_then_recover)
    assert len(attempts) == 1
    code, info, before, after = attempts[0]
    assert code == 1 and info["ok"] is False
    assert info["error"]["reason"] == "resource_busy" and info["error"]["is_retryable"] is True
    assert before == after and json.loads(after)["stop_requested"] is True
    assert (stopped["status"], stopped["processed"]) == ("cancelled", 1)
    database = tmp_path / "work" / "state.sqlite3"
    with StateStore(database) as state:
        assert [r["to_state"] for r in state.run_events(stopped["run_id"])] == ["running", "cancelled"]
        assert state.stats()["frontier"] == {"done": 1, "pending": 2}

    # The recovery command is preparation; only the actual resumed run resets stop.
    assert recovery.execute(str(path), "continue")["recovered_runs"] == []
    assert control.path.read_bytes() == after
    resumed = service.run(resume=True)
    assert (resumed["status"], resumed["processed"]) == ("succeeded", 2)
    with StateStore(database) as state:
        assert state.stats()["frontier"] == {"done": 3}
        assert state.stats()["responses"] == 3


def test_live_paused_run_keeps_its_claims_and_unowned_run_recovers(tmp_path):
    path = _project(tmp_path)
    config = load_config(path)
    control = RunControl(config.workspace)
    with Pipeline(config) as pipeline:
        state = pipeline.state
        run_id = state.start_run(config.project_name, str(path))
        state.enqueue(seed(config)[0])
        assert len(state.claim(1)) == 1
        assert state.begin_export(run_id, "fixture", "batch")
        state.transition_run(run_id, "paused")
        control.pause()
        before = control.path.read_bytes()

        with pytest.raises(TimeoutError):
            recovery.execute(str(path), "continue")
        assert control.path.read_bytes() == before
        assert state.latest_run()["status"] == "paused"
        assert state.stats()["frontier"] == {"in_progress": 1}
        assert state.export_commit("batch")["status"] == "running"

    # A stale lock file after close is not ownership. The very same unfinished
    # rows can now be recovered, even if they were written only moments ago.
    assert recovery.execute(str(path), "continue")["recovered_runs"] == [run_id]
    with StateStore(config.workspace / "state.sqlite3") as state:
        assert state.latest_run()["status"] == "retrying"
        assert state.stats()["frontier"] == {"pending": 1}
        assert state.export_commit("batch")["status"] == "retrying"


def test_missing_database_does_not_create_run_controls(tmp_path):
    path = _project(tmp_path)
    assert recovery.execute(str(path), "continue")["recovered_runs"] == []
    assert not (tmp_path / "work").exists()
