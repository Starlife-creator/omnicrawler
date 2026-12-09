"""End-to-end custody tests: only the failed file's processor is invoked."""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

from omnicrawler.core.config import load_config
from omnicrawler.core.models import CrawlRequest
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.state import StateStore

from .. import test_candidate_data_contract_workers as candidate
from ..test_plugin_record_batch import _simulated_wire, _task

market_candidates = candidate.market_fixture


def _latest(db):
    with StateStore(db) as state:
        return state.latest_run()["run_id"]


def _hash(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _digest_state(db):
    with StateStore(db) as state:
        return [state.rows(f"SELECT * FROM {table} ORDER BY rowid") for table in
                ("runs", "frontier", "records", "responses", "errors", "stage_checkpoints")]


def _prepare(tmp_path, monkeypatch):
    task, _ = _task(tmp_path, modes=("valid-a", "valid-b"))
    calls = _simulated_wire(monkeypatch)
    delivered = ApplicationService(task).run()
    paths = [Path(delivered["export"]["files"][kind]) for kind in ("jsonl", "csv")]
    db = load_config(task).workspace / "state.sqlite3"
    b = tmp_path / "parts-1.csv"
    b.write_bytes(b"bad")
    with pytest.raises(ValueError, match="已保留旧导出"):
        ApplicationService(task).run()
    return task, calls, paths, db, _latest(db)


def test_only_failed_source_runs_and_a_failed_retry_can_itself_be_repaired(tmp_path, monkeypatch):
    task, calls, paths, db, parent = _prepare(tmp_path, monkeypatch)
    previous = [_hash(p) for p in paths]
    summary = db.parent / "output" / "pipeline_summary.json"
    old_summary = _hash(summary)
    other = CrawlRequest("https://unrelated.invalid/never-contact-me")
    with StateStore(db) as state:
        state.enqueue(other)
        unrelated = state.rows("SELECT * FROM frontier WHERE fingerprint=?", (other.fingerprint,))
        before_records = state.rows("SELECT * FROM records WHERE run_id=? ORDER BY record_id", (parent,))
        before_run = state.rows("SELECT * FROM runs WHERE run_id=?", (parent,))
    calls.clear()
    with pytest.raises(ValueError, match="已保留旧导出"):
        ApplicationService(task).run(retry_batch_from=parent)
    assert len([1 for op, offer in calls if op == "processor.process" and offer]) == 1
    assert previous == [_hash(p) for p in paths] and old_summary == _hash(summary)
    second_attempt = _latest(db)
    assert second_attempt != parent
    (tmp_path / "parts-1.csv").write_bytes(b"fixed")
    calls.clear()
    restored = ApplicationService(task).run(retry_batch_from=second_attempt)
    assert restored["status"] == "succeeded" and restored["records"] == 4 and restored["processed"] == 1
    assert restored["batch_retry"] == {"parent_run_id": second_attempt, "reused_sources": 1, "retried_sources": 1}
    assert len([1 for op, offer in calls if op == "processor.process" and offer]) == 1
    a = CrawlRequest((tmp_path / "parts-0.csv").as_uri()).fingerprint
    b = CrawlRequest((tmp_path / "parts-1.csv").as_uri()).fingerprint
    with StateStore(db) as state:
        assert state.rows("SELECT * FROM records WHERE run_id=? ORDER BY record_id", (parent,)) == before_records
        assert state.rows("SELECT * FROM runs WHERE run_id=?", (parent,)) == before_run
        assert state.rows("SELECT * FROM frontier WHERE fingerprint=?", (other.fingerprint,)) == unrelated
        assert state.rows("SELECT request_fingerprint AS fp FROM responses WHERE run_id=?", (restored["run_id"],)) == [{"fp": b}]
        assert state.checkpoint(restored["run_id"], "plugin_batch_delivery", "required")["status"] == "succeeded"
    rows = [json.loads(line) for line in paths[0].read_text("utf8").splitlines()]
    assert len({row["data"]["plugin_record_key"] for row in rows}) == 4
    for row in rows:
        proof = row["evidence"]["plugin_batch"]
        fp = proof["request_fingerprint"]
        assert fp in {a, b}
        if fp == a:
            assert proof["run_id"] == parent
            assert row["evidence"]["batch_reuse"]["from_run_id"] == second_attempt
            assert row["evidence"]["batch_reuse"]["origin_record_id"] in {r["record_id"] for r in before_records}
        else:
            assert proof["run_id"] == restored["run_id"] and "batch_reuse" not in row["evidence"]
    assert restored["frontier"].get("failed", 0) == 0
    assert previous != [_hash(p) for p in paths]
    assert ApplicationService(task).export(restored["run_id"])["records"] == 4


@pytest.mark.parametrize("target", ["origin", "previous"])
def test_chained_retry_rejects_bool_changed_to_equal_python_integer(tmp_path, monkeypatch, target):
    from omnicrawler.core.utils import json_text

    from .. import test_plugin_record_batch as trial

    monkeypatch.setattr(trial, "ROWS", [{**r, "data": {**r["data"], "active": True}} for r in trial.ROWS])
    task, calls, paths, db, origin = _prepare(tmp_path, monkeypatch)
    # Two failed attempts make the immediate parent and original producer
    # observations distinct. Either link must prove exact JSON scalar types.
    with pytest.raises(ValueError, match="已保留旧导出"):
        ApplicationService(task).run(retry_batch_from=origin)
    previous = _latest(db)
    with pytest.raises(ValueError, match="已保留旧导出"):
        ApplicationService(task).run(retry_batch_from=previous)
    last = _latest(db)
    with StateStore(db) as state:
        row = state.rows("SELECT record_id,data_json FROM records WHERE run_id=? ORDER BY record_id LIMIT 1",
                         (origin if target == "origin" else previous,))[0]
        old = json.loads(row["data_json"])
        assert old["active"] is True
        changed = json_text({**old, "active": 1})
        assert changed != row["data_json"] and json.loads(changed) == old
        state.conn.execute("UPDATE records SET data_json=? WHERE record_id=?", (changed, row["record_id"]))
        state.conn.commit()
    before = _digest_state(db)
    old_files = [_hash(path) for path in paths]
    calls.clear()
    with pytest.raises(ValueError, match="复用来源"):
        ApplicationService(task).run(retry_batch_from=last)
    assert not calls and _digest_state(db) == before and [_hash(path) for path in paths] == old_files


def test_required_export_failure_invalidates_provisional_seal(tmp_path, monkeypatch):
    from omnicrawler.pipeline._exports import _PipelineExports

    task, _, paths, db, parent = _prepare(tmp_path, monkeypatch)
    previous = [_hash(p) for p in paths]
    (tmp_path / "parts-1.csv").write_bytes(b"fixed")

    def fail_export(_self, _run):
        raise OSError("synthetic required exporter failure")

    with monkeypatch.context() as patch:
        patch.setattr(_PipelineExports, "_run_exports", fail_export)
        with pytest.raises(OSError, match="synthetic required"):
            ApplicationService(task).run(retry_batch_from=parent)
    failed = _latest(db)
    assert previous == [_hash(p) for p in paths]
    with StateStore(db) as state:
        seal = state.checkpoint(failed, "plugin_batch_delivery", "required")
        assert seal["status"] == "failed" and seal["payload"]["reason"] == "retry_export_incomplete"
    with pytest.raises(ValueError, match="核对各项交付回执和实际文件"):
        ApplicationService(task).export(failed)
    with pytest.raises(ValueError, match="导出或收尾失败"):
        ApplicationService(task).run(retry_batch_from=failed)


def test_success_source_changed_while_failed_processor_runs_cannot_seal(tmp_path, monkeypatch):
    from omnicrawler.plugins.plugin_subprocess_adapter import _SubprocessSessionHost

    task, _, paths, db, parent = _prepare(tmp_path, monkeypatch)
    previous = [_hash(p) for p in paths]
    (tmp_path / "parts-1.csv").write_bytes(b"fixed")
    call = _SubprocessSessionHost.call

    def change_original(host, op, payload):
        response = call(host, op, payload)
        if payload.get("record_batch_offer"):
            (tmp_path / "parts-0.csv").write_bytes(b"edited during recovery")
        return response

    monkeypatch.setattr(_SubprocessSessionHost, "call", change_original)
    with pytest.raises(ValueError, match="补跑期间输入发生变化"):
        ApplicationService(task).run(retry_batch_from=parent)
    assert previous == [_hash(p) for p in paths]
    with StateStore(db) as state:
        assert state.checkpoint(state.latest_run()["run_id"], "plugin_batch_delivery", "required")["status"] == "failed"


@pytest.mark.parametrize("change", ["source", "config", "remove", "row", "wrong-id", "stale"])
def test_mismatches_refused_before_run_queue_or_old_delivery_changes(tmp_path, monkeypatch, change):
    task, calls, paths, db, parent = _prepare(tmp_path, monkeypatch)
    if change == "source":
        (tmp_path / "parts-0.csv").write_bytes(b"changed")
    elif change == "remove":
        (tmp_path / "parts-0.csv").unlink()
    elif change == "config":
        cfg = json.loads(task.read_bytes())
        cfg["extract"]["processor_options"] = {"changed": True}
        task.write_text(json.dumps(cfg), encoding="utf8")
    elif change == "row":
        with StateStore(db) as state:
            state.conn.execute("UPDATE records SET data_json=json_set(data_json,'$.sku','edited') WHERE run_id=?", (parent,))
            state.conn.commit()
    elif change == "stale":
        with StateStore(db) as state:
            latest = state.start_run("another-task", str(task))
            state.finish_run(latest, "failed", {})
    elif change == "wrong-id":
        parent = "000001175500"
    snapshot = _digest_state(db)
    previous = [_hash(p) for p in paths]
    calls.clear()
    with pytest.raises(ValueError, match="完整重跑"):
        ApplicationService(task).run(retry_batch_from=parent)
    assert calls == [] and _digest_state(db) == snapshot and [_hash(p) for p in paths] == previous


@pytest.mark.skipif(sys.platform != "linux", reason="requires a strict Linux worker")
def test_market_csv_worker_incremental_repair_is_a_full_delivery(tmp_path, market_candidates):
    market, _ = market_candidates
    candidate._application(tmp_path, market, "csv-to-records", "1.0.4", "csv", "id,title\n001,alpha\n",
                           {"batch_key": "id"}, batch=True)
    task = tmp_path / "task.json"
    b = tmp_path / "second.csv"
    b.write_bytes(b"id,title\n002,beta\n")
    cfg = json.loads(task.read_bytes())
    cfg["source"]["local_files"].append(b.name)
    task.write_text(json.dumps(cfg), encoding="utf8")
    initial = ApplicationService(task).run()
    jsonl = Path(initial["export"]["files"]["jsonl"])
    old = _hash(jsonl)
    b.write_bytes(b"id,title\n002,duplicate\n002,conflict\n")
    with pytest.raises(ValueError, match="已保留旧导出"):
        ApplicationService(task).run()
    assert _hash(jsonl) == old
    db = load_config(task).workspace / "state.sqlite3"
    parent = _latest(db)
    b.write_bytes(b"id,title\n002,fixed\n")
    done = ApplicationService(task).run(retry_batch_from=parent)
    assert done["status"] == "succeeded" and done["responses"] == done["processed"] == 1
    rows = [json.loads(line) for line in jsonl.read_text("utf-8").splitlines()]
    assert {r["data"]["id"]: r["data"]["title"] for r in rows} == {"001": "alpha", "002": "fixed"}
    assert {r["evidence"]["plugin_batch"]["run_id"] for r in rows} == {parent, done["run_id"]}
