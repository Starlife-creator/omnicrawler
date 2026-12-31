from __future__ import annotations

import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from typing import Any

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
    base: dict[str, Any] = {
        "project": {"name": "revision", "task_id": "revision-test", "root": ".", "workspace": "work"},
        "source": {"kind": "file", "local_files": ["first.json", "second.json"]},
        "crawl": {"concurrency": 1, "max_pages": 10},
        "extract": {"mode": "json", "item_path": "$[*]", "fields": {"id": {"path": "id"}}},
    }
    changed: dict[str, Any] = {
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


def test_live_rule_change_preview_scans_scope_and_rejects_stale_bindings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnicrawler.services.revision_table import LiveTable
    from omnicrawler.services.run_revision_preview import preview_live_rule_change

    table = LiveTable(tmp_path / "live.sqlite3")
    table.init([{"entity": entity, "fields": {"group": group, "score": index}}
                for index, (entity, group) in enumerate([("a", "x"), ("b", "y"), ("c", "x"),
                                                           ("d", "y"), ("e", "x")])])

    def bump(_entity: str, fields: dict[str, int]) -> dict[str, int]:
        return {**fields, "score": fields["score"] + 1}

    bindings: dict[str, object] = {
        "rule_spec": {"rule": "bump", "version": 1},
        "input_spec": {"run": "r1", "watermark": 1},
        "scope_spec": {"target": "x"},
        "lock_spec": {"lock": "lock-1"},
    }
    before = table.digest()
    calls: list[dict[str, Any]] = []
    original_query = table.query

    def counted_query(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        return original_query(*args, **kwargs)

    monkeypatch.setattr(table, "query", counted_query)
    preview = preview_live_rule_change(table, bump, filters={"group": "x"}, page_size=2, **bindings)
    assert preview["scanned"] == 3 and preview["scope_total"] == 3
    assert len(calls) == 3
    with pytest.raises(ValueError, match="每页行数"):
        preview_live_rule_change(table, bump, page_size=501, **bindings)
    assert preview["affected_ids"] == ["a", "c", "e"] and preview["applied"] is False
    assert table.digest() == before
    token = preview["preview_token"]
    stale = [
        ("rule", {**bindings, "rule_spec": {"rule": "bump", "version": 2}}),
        ("input", {**bindings, "input_spec": {"run": "r1", "watermark": 2}}),
        ("scope", {**bindings, "scope_spec": {"target": "y"}}),
        ("lock", {**bindings, "lock_spec": {"lock": "lock-2"}}),
    ]
    for label, changed_bindings in stale:
        changed = preview_live_rule_change(
            table, bump, filters={"group": "x"} if label != "scope" else {"group": "y"},
            page_size=2, **changed_bindings,
        )
        kwargs = {f"{label}_sha256": changed[f"{label}_sha256"]
                  for label in ("rule", "input", "scope", "lock")}
        with pytest.raises(ValueError, match="旧预览已失效"):
            table.apply_preview(token, **kwargs)
    assert table.digest() == before

    applied = table.apply_preview(
        token, rule_sha256=preview["rule_sha256"], input_sha256=preview["input_sha256"],
        scope_sha256=preview["scope_sha256"], lock_sha256=preview["lock_sha256"],
    )
    assert applied["applied"] == 3 and applied["watermark"] == 2
    diff = table.diff(1, 2)
    assert diff["affected_ids"] == ["a", "c", "e"] and diff["changed_count"] == 3
    with pytest.raises(ValueError, match="预览后发生变化"):
        table.apply_preview(
            token, rule_sha256=preview["rule_sha256"], input_sha256=preview["input_sha256"],
            scope_sha256=preview["scope_sha256"], lock_sha256=preview["lock_sha256"],
        )

    later = preview_live_rule_change(table, bump, filters={"group": "y"}, page_size=2, **bindings)
    table.apply([{"entity": "d", "version": 2, "fields": {"group": "y", "score": 99}}])
    with pytest.raises(ValueError, match="预览后发生变化"):
        table.apply_preview(
            later["preview_token"], rule_sha256=later["rule_sha256"],
            input_sha256=later["input_sha256"], scope_sha256=later["scope_sha256"],
            lock_sha256=later["lock_sha256"],
        )
