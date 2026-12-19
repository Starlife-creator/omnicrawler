"""Canonical products and the SQLite export receipt must agree after handled failures."""
from __future__ import annotations

import errno
import json
import sqlite3
from pathlib import Path

import pytest

from omnicrawler.core.config import load_config
from omnicrawler.pipeline import Pipeline, _exports, exporters
from omnicrawler.pipeline.export_receipts import export_receipts_match
from omnicrawler.state import StateStore


@pytest.fixture
def pipeline(tmp_path):
    source = tmp_path / "amount.json"
    source.write_bytes(b'[{"amount":100}]')
    path = tmp_path / "task.json"
    path.write_text(json.dumps({
        "project": {"name": "receipt", "root": ".", "workspace": "ws"},
        "source": {"kind": "file", "local_files": [source.name]},
        "extract": {"mode": "json", "item_path": "$[*]", "fields": {"amount": {"path": "amount"}}},
        "outputs": {"xlsx": False, "jsonl": True, "csv": True},
        "egress": {"enabled": False},
    }), encoding="utf-8")
    with Pipeline(load_config(path)) as pipe:
        yield pipe, source


def _read(state, run):
    key = f"{run}:export:default"
    commit = state.export_commit(key)
    check = state.checkpoint(run, "export_input", key)
    assert commit["status"] == check["status"] == "succeeded"
    result = commit["result"]
    assert export_receipts_match(state.path.parent, result, check["payload"]["output_receipts"])
    assert Path(result["files"]["summary"]) == state.path.parent / "output" / "summary.json"
    return commit, check


def _products(commit):
    return {Path(f): Path(f).read_bytes() for f in commit["result"]["files"].values()}


def _edit(state, run, amount):
    row, = state.rows("SELECT record_id FROM records WHERE run_id=?", (run,))
    state.edit_record(row["record_id"], "amount", amount)


def _fail(monkeypatch, state, fault):
    if fault == "review":
        finish = state.finish_export

        def review(key, *args, **kwargs):
            assert not state.conn.in_transaction
            with StateStore(state.path) as peer:
                _edit(peer, key.removesuffix(":export:default"), 201)
            finish(key, *args, **kwargs)

        monkeypatch.setattr(state, "finish_export", review)
        return ValueError, "导出过程中.*已变化"
    if fault == "receipt":
        def unreadable(*_args):
            assert not state.conn.in_transaction
            raise OSError("receipt read failed")

        monkeypatch.setattr(_exports, "capture_export_receipts", unreadable)
        return OSError, "receipt read failed"
    state.conn.execute("""CREATE TEMP TRIGGER deny_commit BEFORE UPDATE ON export_commits
        WHEN NEW.status='succeeded' BEGIN SELECT RAISE(ABORT,'receipt rejected'); END;""")
    return sqlite3.IntegrityError, "receipt rejected"


@pytest.mark.parametrize("case", ["first", "new", "refresh"])
@pytest.mark.parametrize("fault", ["review", "receipt", "ledger"])
def test_default_rollback_and_retry_keep_the_same_operation(pipeline, monkeypatch, case, fault):
    pipe, source = pipeline
    state, output = pipe.state, pipe.workspace / "output"
    if case != "first":
        prior = pipe.run(run_pdf=False)["run_id"]
        saved, proof = _read(state, prior)
        original = _products(saved)
    source.write_bytes(b'[{"amount":200}]')
    if case == "refresh":
        _edit(state, prior, 200)
    with monkeypatch.context() as patch:
        error, message = _fail(patch, state, fault)
        with pytest.raises(error, match=message):
            if case == "refresh":
                pipe._run_exports(prior, force=True)
            else:
                pipe.run(run_pdf=False)
        if fault == "ledger":
            state.conn.execute("DROP TRIGGER deny_commit")

    latest = state.list_runs()[0]
    run = latest["run_id"]
    assert latest["status"] == ("succeeded" if case == "refresh" else "failed")
    key = f"{run}:export:default"
    failed = state.export_commit(key)
    assert failed["status"] == "failed"
    assert not list(output.glob(".delivery-*"))
    if case == "first":
        assert not (output / "summary.json").exists() and not (output / "records.jsonl").exists()
    else:
        assert _products(saved) == original
        if case == "refresh":
            assert run == prior and failed["previous_success"] == saved["result"]
            assert state.checkpoint(run, "export_input", key) == proof
            assert export_receipts_match(pipe.workspace, saved["result"], proof["payload"]["output_receipts"])
        else:
            assert run != prior and _read(state, prior) == (saved, proof)
    if case != "refresh":
        assert state.checkpoint(run, "export_input", key) is None

    pipe._run_exports(run, force=True)
    commit, _ = _read(state, run)
    assert commit["run_id"] == run and json.loads((output / "summary.json").read_bytes())["run_id"] == run
    assert json.loads((output / "records.jsonl").read_bytes())["data"]["amount"] == (201 if fault == "review" else 200)
    assert len(state.rows("SELECT idempotency_key FROM export_commits WHERE run_id=?", (run,))) == 1


@pytest.mark.parametrize("fault", ["ack", "cleanup"])
def test_error_after_commit_does_not_invalidate_accepted_products(pipeline, monkeypatch, fault):
    pipe, source = pipeline
    pipe.run(run_pdf=False)
    source.write_bytes(b'[{"amount":200}]')
    finish = pipe.state.finish_export

    def ack(*args, **kwargs):
        finish(*args, **kwargs)
        raise OSError("acknowledgment lost")

    def cleanup(_stage):
        raise PermissionError(errno.EACCES, "busy")

    if fault == "ack":
        monkeypatch.setattr(pipe.state, "finish_export", ack)
    else:
        monkeypatch.setattr(exporters, "_RMTREE", cleanup)
    if fault == "ack":
        result = pipe.run(run_pdf=False)
        assert result["status"] == "succeeded"
    else:
        with pytest.raises(OSError, match="交付临时目录未清理"):
            pipe.run(run_pdf=False)
    latest = pipe.state.list_runs()[0]
    assert latest["status"] == ("succeeded" if fault == "ack" else "failed")
    commit, _ = _read(pipe.state, latest["run_id"])
    assert json.loads(Path(commit["result"]["files"]["jsonl"]).read_bytes())["data"]["amount"] == 200
    summary = json.loads((pipe.workspace / "output/pipeline_summary.json").read_bytes())
    if fault == "ack":
        assert summary["export"]["run_id"] == latest["run_id"]
    else:
        assert summary["export"]["delivery_outcome"]["publication"]["status"] == "committed"

@pytest.mark.parametrize("committed", [False, True])
def test_unreadable_ledger_keeps_both_generations_for_recovery(pipeline, monkeypatch, committed):
    pipe, source = pipeline
    saved, _ = _read(pipe.state, pipe.run(run_pdf=False)["run_id"])
    original = _products(saved)
    source.write_bytes(b'[{"amount":200}]')
    finish = pipe.state.finish_export

    def unknown(*args, **kwargs):
        if committed:
            finish(*args, **kwargs)

        def no_receipt(_key):
            raise sqlite3.OperationalError("ledger offline")

        monkeypatch.setattr(pipe.state, "export_commit", no_receipt)
        raise OSError("acknowledgment lost")

    monkeypatch.setattr(pipe.state, "finish_export", unknown)
    with pytest.raises(RuntimeError, match="回执状态无法确认"):
        pipe.run(run_pdf=False)
    latest = pipe.state.list_runs()[0]
    key = latest["run_id"] + ":export:default"
    assert pipe.state.export_receipt_status(key) == ("succeeded" if committed else "running")
    output = pipe.workspace / "output"
    backup, = output.glob(".delivery-*/.rollback")
    assert all((backup / path.name).read_bytes() == data for path, data in original.items())
    assert json.loads((output / "records.jsonl").read_bytes())["data"]["amount"] == 200
    summary = json.loads((output / "pipeline_summary.json").read_bytes())
    assert summary["export"]["delivery_outcome"]["publication"]["status"] == "unknown"
