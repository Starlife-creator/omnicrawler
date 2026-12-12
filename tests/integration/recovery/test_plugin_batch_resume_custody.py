"""A partially accepted batch is not an ordinary frontier, including after editing a task."""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

from omnicrawler.commands.recovery import execute as recover
from omnicrawler.core.config import load_config
from omnicrawler.core.models import CrawlRequest
from omnicrawler.pipeline_ops.record_batch_delivery import batch_input_manifest
from omnicrawler.runtime.run_control import RunControl
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.state import StateStore

from .. import test_candidate_data_contract_workers as data_workers
from ..test_plugin_record_batch import _known_unsupported, _simulated_wire, _task

market_candidates = data_workers.market_fixture


def _snapshot(task):
    db = load_config(task).workspace / "state.sqlite3"
    with StateStore(db) as state:
        return (
            state.rows("SELECT run_id,status FROM runs ORDER BY run_id"),
            state.rows("SELECT fingerprint,status,attempts,last_error FROM frontier ORDER BY fingerprint"),
        )


def _hash(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.mark.parametrize("remove_setting", [False, True], ids=["current-selection", "edited-task"])
def test_failed_batch_requires_a_fresh_run_without_rewriting_the_frontier(tmp_path, monkeypatch, remove_setting):
    # The canned transport exercises the real service, recovery facade, queue,
    # durable seals and file publication without loading a plugin into the host.
    task, _ = _task(tmp_path, modes=("valid", "valid"))
    _simulated_wire(monkeypatch)
    _exercise_recovery(task, tmp_path / "parts-1.csv", b"bad", b"fixed", remove_setting=remove_setting)



@pytest.mark.parametrize("actual", [False, True], ids=["simulated-wire", "strict-worker"])
def test_cancelled_batch_keeps_old_delivery_and_custody(tmp_path, monkeypatch, capsys, actual):
    from omnicrawler.commands.run_task import _print_summary

    task, _ = _task(tmp_path, modes=("valid",) * 8)
    if actual:
        monkeypatch.delenv("OMNICRAWL_ALLOW_UNSANDBOXED_PLUGIN", raising=False)
        monkeypatch.delenv("OMNICRAWL_PLUGIN_SIGNATURE_POLICY", raising=False)
    else:
        _simulated_wire(monkeypatch)
    workspace = load_config(task).workspace
    db = workspace / "state.sqlite3"
    try:
        delivered = ApplicationService(task).run()
    except ValueError:
        with StateStore(db) as state:
            latest = state.latest_run()
            if actual and latest and _known_unsupported(state, latest["run_id"]):
                pytest.skip("strict OS worker unavailable; no fallback execution")
        raise
    destinations = [Path(delivered["export"]["files"][fmt]) for fmt in ("jsonl", "csv")]
    before = [p.read_bytes() for p in destinations]

    events = []
    control = RunControl(workspace)

    def on_event(event, payload):
        events.append((event, payload))
        if event == "crawl_progress" and payload["processed"] == 1:
            control.request_stop()

    service = ApplicationService(task)
    result = service.run(callback=on_event)

    # ApplicationService wraps the pipeline summary only after the completion event.
    expected_execution = {
        "max_pages": load_config(task).section("crawl").get("max_pages"),
        "resume": False,
        "retry_failed": False,
        "bound_to_trial": False,
    }
    assert result["execution"] == expected_execution
    assert len(result["plan_hash"]) == 64
    pipeline_summary = {key: value for key, value in result.items() if key not in {"plan_hash", "execution"}}
    assert ("completed", pipeline_summary) in events
    assert result["status"] == "cancelled"
    assert result["batch_delivery"]["status"] == "not_published"
    assert result["batch_delivery"]["reason"] == "cancelled"
    assert "export" not in result
    _print_summary(result)
    text = capsys.readouterr().out
    assert "任务 cancelled" in text
    assert "已保留旧导出" in text
    assert json.loads(Path(result["pipeline_summary"]).read_bytes()) == pipeline_summary
    assert 0 < result["processed"] < 8
    assert [p.read_bytes() for p in destinations] == before
    with StateStore(db) as state:
        latest = state.latest_run()
        assert latest is not None and latest["status"] == "cancelled"
        seal = state.checkpoint(result["run_id"], "plugin_batch_delivery", "required")
        assert seal is not None and seal["status"] == "failed"
        assert seal["payload"]["reason"] == "cancelled"
        assert not state.rows("SELECT 1 FROM errors WHERE run_id=?", (result["run_id"],))
        assert state.rows("SELECT 1 FROM frontier WHERE status='pending' LIMIT 1")
        assert not state.rows("SELECT 1 FROM frontier WHERE status='in_progress'")
    with pytest.raises(ValueError, match="已保留旧导出"):
        service.export(result["run_id"])
    with pytest.raises(ValueError, match="完整"):
        service.run(resume=True)
    assert service.export(delivered["run_id"])["records"] == 16
    assert [p.read_bytes() for p in destinations] == before
    assert service.run()["status"] == "succeeded"


def _exercise_recovery(task, second, corrupt, corrected, *, remove_setting):
    delivered = ApplicationService(task).run()
    destinations = [Path(delivered["export"]["files"][fmt]) for fmt in ("jsonl", "csv")]
    before = [_hash(p) for p in destinations]
    assert len(destinations[0].read_text(encoding="utf8").splitlines()) == 4
    second.write_bytes(corrupt)
    with pytest.raises(ValueError, match="已保留旧导出"):
        ApplicationService(task).run()
    snapshot = _snapshot(task)
    assert {row["status"] for row in snapshot[0]} == {"succeeded", "failed"}
    failed = [item["fingerprint"] for item in snapshot[1] if item["status"] == "failed"]
    assert len(failed) == 1
    original = task.read_bytes()
    if remove_setting:
        settings = json.loads(original)
        settings["extract"].pop("plugin_batch")
        task.write_text(json.dumps(settings), encoding="utf8")

    overview = recover(str(task), "overview")
    assert overview["recommended_action"] == "start_new"
    for action in ("continue", "retry-failed"):
        assert not overview["action_previews"][action]["available"]
        assert "完整" in overview["action_previews"][action]["effect"]
    # Reading the recovery state and the previous successful delivery is still legal.
    failures = recover(str(task), "failures")
    assert failures["total"] == 1
    assert failures["failures"][0]["next_action"] == "repair_inputs_then_run_all"
    assert ApplicationService(task).export(delivered["run_id"])["records"] == 4
    assert [_hash(p) for p in destinations] == before
    for action, options in (("continue", {}), ("retry-failed", {}), ("retry-failed", {"fingerprints": failed})):
        with pytest.raises(ValueError, match="完整"):
            recover(str(task), action, **options)
        assert _snapshot(task) == snapshot
    for run_options in ({"resume": True}, {"retry_failed": True}):
        with pytest.raises(ValueError, match="完整"):
            ApplicationService(task).run(**run_options)
        assert _snapshot(task) == snapshot
    assert [_hash(p) for p in destinations] == before

    # Fix the failed input, restore the producer definition, and run *all*
    # selected inputs again. This is a distinct run, not a partial repair.
    task.write_bytes(original)
    second.write_bytes(corrected)
    complete = ApplicationService(task).run()
    assert complete["status"] == "succeeded" and complete["records"] == 4
    lines = [json.loads(line) for line in destinations[0].read_text(encoding="utf8").splitlines()]
    assert len({row["source_url"] for row in lines}) == 2
    assert all(row["evidence"]["plugin_batch"]["run_id"] == complete["run_id"] for row in lines)
    # An earlier failure is not a permanent workspace lock. After a fully
    # sealed latest run the ordinary task again has its own recovery semantics.
    settings = json.loads(original)
    settings["extract"].pop("plugin_batch")
    task.write_text(json.dumps(settings), encoding="utf8")
    assert recover(str(task), "retry-failed")["retried"] == 0
    return lines


@pytest.mark.skipif(sys.platform != "linux", reason="requires the strict Linux subprocess worker")
def test_csv_candidate_recovers_all_inputs_after_bad_second_source(tmp_path, market_candidates):
    market, _fixture = market_candidates
    data_workers._application(
        tmp_path, market, "csv-to-records", "1.0.4", "csv", "sku,title\n001,alpha\n002,beta\n",
        {"batch_key": "sku"}, batch=True,
    )
    task = tmp_path / "task.json"
    second = tmp_path / "more.csv"
    second.write_bytes(b"sku,title\n003,gamma\n004,delta\n")
    settings = json.loads(task.read_bytes())
    settings["source"]["local_files"].append(second.name)
    task.write_text(json.dumps(settings), encoding="utf-8")
    lines = _exercise_recovery(
        task, second, b"sku,title\n003,gamma\n003,conflict\n", b"sku,title\n003,fixed\n004,delta\n",
        remove_setting=True,
    )
    assert {row["data"]["sku"]: row["data"]["title"] for row in lines} == {
        "001": "alpha", "002": "beta", "003": "fixed", "004": "delta",
    }


def test_shared_frontier_stays_in_custody_until_matching_task_and_input_set_seal(tmp_path):
    def task(name, filename, source):
        path = tmp_path / filename
        path.write_text(json.dumps({
            "project": {"name": name, "task_id": name, "workspace": "work"},
            "source": {"kind": "file", "local_files": source},
        }), encoding="utf8")
        return load_config(path)

    for name in ("a.csv", "b.csv", "n.csv"):
        (tmp_path / name).write_text("sku\n001\n", encoding="utf8")
    selected = task("parts", "selected.json", ["a.csv", "b.csv"])
    moved = task("parts", "moved.json", ["a.csv", "b.csv"])
    other = task("notes", "other.json", ["n.csv"])
    selected.workspace.mkdir(parents=True, exist_ok=True)
    db = selected.workspace / "state.sqlite3"
    a, b, n = [CrawlRequest((tmp_path / name).as_uri()) for name in ("a.csv", "b.csv", "n.csv")]

    def batch_receipt(state, cfg, status, sources):
        run = state.start_run("parts", str(cfg.path), task_id="parts")
        state.save_checkpoint(run, "plugin_batch_inputs", "selection", batch_input_manifest(r.fingerprint for r in sources))
        state.save_checkpoint(run, "plugin_batch_delivery", "required", {}, status=status)
        state.finish_run(run, status, {})

    with StateStore(db) as state:
        batch_receipt(state, selected, "failed", [a, b])
        latest = state.start_run("notes", str(other.path), task_id="notes")
        state.finish_run(latest, "failed", {})
        for req in (b, n):
            state.enqueue(req)
            assert state.mark_failed(req, ValueError("synthetic bad input"), 1, retryable=False) == 1
    before = _snapshot(other.path)
    for path in (selected.path, moved.path, other.path):
        assert recover(str(path), "overview")["recommended_action"] == "start_new"
    for action, options in (("retry-failed", {"limit": 1}), ("retry-failed", {"fingerprints": [b.fingerprint]}),
                            ("continue", {})):
        with pytest.raises(ValueError, match="原任务配置"):
            recover(str(other.path), action, **options)
        assert _snapshot(other.path) == before
    for run_options in ({"resume": True}, {"retry_failed": True}):
        with pytest.raises(ValueError, match="原任务配置"):
            ApplicationService(other.path).run(**run_options)
        assert _snapshot(other.path) == before

    # A new batch for only one originally selected source cannot release a failed two-source batch.
    with StateStore(db) as state:
        batch_receipt(state, moved, "succeeded", [a])
    with pytest.raises(ValueError, match="原任务配置"):
        recover(str(other.path), "retry-failed", fingerprints=[b.fingerprint])
    # Same stable task ID, same two local sources, full success: unrelated normal recovery is restored.
    with StateStore(db) as state:
        batch_receipt(state, moved, "succeeded", [a, b])
    assert recover(str(other.path), "retry-failed", fingerprints=[n.fingerprint])["retried"] == 1
    assert [r["fingerprint"] for r in _snapshot(other.path)[1] if r["status"] == "failed"] == [b.fingerprint]
