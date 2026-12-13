from __future__ import annotations

import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest

from omnicrawler.cli import main
from omnicrawler.core.config import load_config
from omnicrawler.pipeline import Pipeline
from omnicrawler.runtime.run_control import RunControl
from omnicrawler.services.run_revision_preview import preview_run_revision


def test_running_revision_preview_fences_parent_without_mutating_work(tmp_path: Path, capsys) -> None:
    task, proposed = tmp_path / "task.yaml", tmp_path / "proposed.yaml"
    workspace = tmp_path / "work"
    for name, value in (("first.json", 1), ("second.json", 2)):
        (tmp_path / name).write_text(json.dumps([{"id": value, "tag": "widget"}]), encoding="utf-8")
    base = {
        "project": {"name": "revision", "task_id": "revision-test", "root": ".", "workspace": "work"},
        "source": {"kind": "file", "local_files": ["first.json", "second.json"]},
        "crawl": {"concurrency": 1, "max_pages": 10},
        "extract": {"mode": "json", "item_path": "$[*]", "fields": {"id": {"path": "id"}}},
    }
    changed = {
        **base,
        "extract": {**base["extract"], "fields": {**base["extract"]["fields"], "tag": {"path": "tag"}}},
        "egress": {"allowed_domains": ["test.example"]},
    }
    task.write_text(json.dumps(base), encoding="utf-8")
    proposed.write_text(json.dumps(changed), encoding="utf-8")
    original, comparison = load_config(task), load_config(proposed)
    arrived, release, acknowledged = threading.Event(), threading.Event(), threading.Event()
    allow_next_poll, acknowledged_again = threading.Event(), threading.Event()
    pause_ids = []

    def on_event(event, details):
        if event == "paused":
            pause_ids.append(details["pause_request_id"])
            if len(pause_ids) == 1:
                acknowledged.set()
                assert allow_next_poll.wait(20)
            else:
                acknowledged_again.set()
        if event == "crawl_progress" and details["processed"] == 1:
            arrived.set()
            assert release.wait(20)

    def run():
        with Pipeline(original) as pipeline:
            return pipeline.run(callback=on_event)

    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(run)
        try:
            assert arrived.wait(15)
            control = RunControl(workspace)
            with closing(sqlite3.connect(workspace / "state.sqlite3")) as db:
                run_id, = db.execute("SELECT run_id FROM runs").fetchone()
                count, = db.execute("SELECT count(*) FROM records").fetchone()
            assert count == 1
            with pytest.raises(ValueError, match="暂停"):
                preview_run_revision(original, comparison, run_id)
            pause = control.pause()
            capsys.readouterr()
            main(["plan", "-c", str(task), "--compare", str(proposed), "--revision-run", run_id])
            preview = json.loads(capsys.readouterr().out)
            assert preview["control_generation"] == pause["generation"] and preview["run_id"] == run_id
            assert not preview["applied"] and not preview["safe_point_verified"]
            assert not preview["reuse_verified"] and not preview["new_access_approved"]
            paths = {item["path"]: item["treatment"] for item in preview["changes"]}
            assert paths["extract.fields.tag"] == "local_recompute_candidate"
            assert any(path.startswith("egress.") and treatment == "access_review" for path, treatment in paths.items())
            assert control.read() == pause
            release.set()
            assert acknowledged.wait(10)
            safe = preview_run_revision(original, comparison, run_id)
            assert safe["safe_point_verified"] and safe["safe_point_scope"] == "ordinary_coordinator"
            assert not safe["applied"] and not safe["remaining_budget_verified"] and not safe["new_access_approved"]

            # Both writes happen before the next poll. The old receipt cannot
            # witness a new pause, even if the coordinator never saw "running".
            control.resume()
            new_pause = control.pause()
            assert new_pause["pause_request_id"] != pause["pause_request_id"]
            stale = preview_run_revision(original, comparison, run_id)
            assert not stale["safe_point_verified"] and stale["safe_point_scope"] is None
            allow_next_poll.set()
            assert acknowledged_again.wait(5)
            assert pause_ids == [pause["pause_request_id"], new_pause["pause_request_id"]]
            assert preview_run_revision(original, comparison, run_id)["safe_point_verified"]
            proposed.write_text(json.dumps({
                **changed, "project": {**changed["project"], "workspace": "other-work"},
            }), encoding="utf-8")
            with pytest.raises(ValueError, match="工作区"):
                preview_run_revision(original, load_config(proposed), run_id)
            task.write_text(json.dumps({**base, "crawl": {**base["crawl"], "max_pages": 20}}), encoding="utf-8")
            with pytest.raises(ValueError, match="启动"):
                preview_run_revision(load_config(task), comparison, run_id)
            with closing(sqlite3.connect(workspace / "state.sqlite3")) as db:
                assert db.execute("SELECT count(*) FROM records").fetchone()[0] == count
            control.reset()
            control.pause()
            with pytest.raises(ValueError, match="世代"):
                preview_run_revision(original, comparison, run_id)
        finally:
            RunControl(workspace).request_stop()
            release.set()
            allow_next_poll.set()
        assert future.result(15)["status"] == "cancelled"


def test_an_announced_pause_with_inflight_fetch_is_not_a_safe_point(tmp_path, monkeypatch):
    from omnicrawler.services.getting_started import create_starter

    config = load_config(create_starter(tmp_path))
    began, release, announced = threading.Event(), threading.Event(), threading.Event()
    original_fetch = Pipeline._fetch_checked

    def waiting(pipeline, run_id, request):
        began.set()
        assert release.wait(15)
        return original_fetch(pipeline, run_id, request)

    def run():
        with Pipeline(config) as pipeline:
            return pipeline.run(callback=lambda event, details: announced.set() if event == "paused" else None)

    monkeypatch.setattr(Pipeline, "_fetch_checked", waiting)
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(run)
        try:
            assert began.wait(10)
            control = RunControl(config.workspace)
            pause = control.pause()
            assert announced.wait(10)
            with closing(sqlite3.connect(config.workspace / "state.sqlite3")) as db:
                run_id, = db.execute("SELECT run_id FROM runs").fetchone()
            report = preview_run_revision(config, config, run_id)
            assert report["inflight_observed"] and not report["safe_point_verified"]
            assert control.pause()["pause_request_id"] == pause["pause_request_id"]
            control.resume()
            assert "pause_request_id" not in control.read()
            assert control.pause()["pause_request_id"] != pause["pause_request_id"]
        finally:
            RunControl(config.workspace).request_stop()
            release.set()
        assert future.result(15)["status"] == "cancelled"
