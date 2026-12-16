"""K13: never mistake start acknowledgement for process or delivery identity."""
from __future__ import annotations

import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

pytest.importorskip("PySide6.QtWidgets")

from omnicrawler.gui.core.config_model import CrawlConfig
from omnicrawler.gui.runner import worker_task_runner as worker
from omnicrawler.runtime import execution_backend as runtime
from omnicrawler.runtime.worker_main import WorkerRuntime


def _case(tmp_path):
    runner = worker.WorkerTaskRunner(project_root=tmp_path)
    source = tmp_path / "input.json"
    source.write_bytes(b'{"items":[{"id":"K13"}]}')
    config = CrawlConfig(project_name="round", created_at="2026-01-02T03:04:05",
                         workspace=str(tmp_path / "work"), seed_urls=[source.as_uri()], source_kind="file")
    config.passthrough["source"] = {
        "kind": "file", "local_root": str(tmp_path), "local_files": [source.name],
    }
    config.passthrough["extract"] = {"mode": "json", "item_path": "$.items[*]"}
    path = tmp_path / "configs" / "round_2026-01-02_03-04-05.yaml"
    path.parent.mkdir()
    return runner, config, path


@pytest.mark.parametrize("terminal", ["succeeded", "partial_success", "failed", "cancelled"])
def test_unconfirmed_process_keeps_snapshot_and_reconciles_only_its_own_delivery(
    qapp, tmp_path, monkeypatch, terminal,
):
    # Use the real backend admission and provisional session; no listener, network or live process.
    runner, config, path = _case(tmp_path)
    create = Mock(return_value=SimpleNamespace(pid=12345, poll=lambda: None))
    monkeypatch.setattr(runtime.subprocess, "Popen", create)
    monkeypatch.setattr(runtime, "_worker_address", lambda *_: ("AF_PIPE", "fixture-address"))
    status = Mock(side_effect=RuntimeError("test adapter: response unavailable"))
    monkeypatch.setattr(runner._backend, "status", status)
    finished = []
    runner.task_finished.connect(lambda task, code: finished.append((task, code)))
    try:
        assert runner.start(config)
        session = runner._backend.session
        assert session and runner._backend.session_file
        sid = session.session_id
        original = path.read_bytes()
        assert runner.state == "unconfirmed" and runner.is_running and runner._poller.isActive()
        assert not runner.start(config) and not runner.attach(tmp_path / "other-session.json")
        runner._poll()
        assert runner.state == "unconfirmed" and not finished
        run_id = "b" * 32
        status.side_effect = None
        status.return_value = {"session_id": "another", "status": "succeeded", "run_id": run_id}
        runner._poll()
        status.return_value = {"session_id": sid, "status": "succeeded"}
        runner._poll()
        assert runner.state == "unconfirmed" and not runner.delivery_run_id
        status.return_value = {"session_id": sid, "status": "running", "working_run_id": run_id}
        runner._poll()
        assert runner.state == "running" and runner.working_run_id == run_id
        status.return_value = {"session_id": sid, "status": "succeeded", "run_id": "a" * 32}
        runner._poll()
        assert runner.state == "unconfirmed" and not runner.delivery_run_id and not finished
        body = WorkerRuntime(runner._backend.session_file)
        body.state = {"status": terminal, "run_id": run_id, "records": 2}
        status.return_value = body._handle({"command": "status"})["result"]
        runner._poll()
        assert runner.state == "unconfirmed" and not finished
        db = sqlite3.connect(tmp_path / "work" / "state.sqlite3")
        try:
            db.execute("CREATE TABLE runs(run_id, status, config_path)")
            db.execute("CREATE TABLE run_identities(run_id, task_key)")
            db.execute("INSERT INTO runs VALUES(?,?,?)", (run_id, terminal, "older.yaml"))
            db.execute("INSERT INTO run_identities VALUES(?,?)", (run_id, "id:" + config.task_id))
            db.commit()
            runner._poll()
            assert runner.state == "unconfirmed" and not finished
            db.execute("UPDATE runs SET config_path=?", (str(path),))
            db.commit()
        finally:
            db.close()
        runner._poll()
        assert runner.state == terminal and runner.delivery_run_id == run_id
        assert create.call_count == 1 and len(finished) == 1
        assert not runner._poller.isActive() and path.read_bytes() == original
    finally:
        runner._poller.stop()



def test_recovery_reopens_same_authentication_context_without_moving_session(qapp, tmp_path, monkeypatch):
    runner, config, path = _case(tmp_path)
    create = Mock(return_value=SimpleNamespace(pid=12345))
    monkeypatch.setattr(runtime.subprocess, "Popen", create)
    monkeypatch.setattr(runtime, "_worker_address", lambda *_: ("AF_PIPE", "fixture-address"))
    monkeypatch.setattr(runner._backend, "status", Mock(side_effect=RuntimeError("no receipt")))
    try:
        assert runner.start(config)
        before = runner._backend.session
        original_session_file = runner._backend.session_file
        assert original_session_file is not None and before is not None
        runner._reconcile_until = 0
        runner._poll()
        assert not runner._poller.isActive() and runner.state == "unconfirmed"
        runner.reconcile_start(original_session_file.with_suffix(".other"))
        assert not runner._poller.isActive()
        runner.reconcile_start(original_session_file)
        assert runner._poller.isActive() and runner._backend.session is before and create.call_count == 1
        assert path.is_file()
    finally:
        runner._poller.stop()
