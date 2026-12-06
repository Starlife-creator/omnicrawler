"""Workspace admission for independently constructed CLI/desktop controllers; no real workers."""

from __future__ import annotations

import hashlib
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from omnicrawler.commands import worker
from omnicrawler.runtime import execution_backend as runtime


def _config(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    path = root / "task.yaml"
    path.write_text("project: {name: worker, root: '.', workspace: work}\n"
                    "source: {kind: static_html, seeds: [https://example.test/]}\n", encoding="utf-8")
    return path


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def workers(monkeypatch):
    """Emulate only the worker's PID publication and authenticated IPC, with inert handles."""
    states = {}
    calls = []

    def popen(command, **_kwargs):
        path = Path(command[-1])
        record = runtime._read_session(path)
        proc = SimpleNamespace(pid=20000 + len(states), returncode=None)
        proc.wait = lambda timeout: proc.returncode
        states[record.session_id] = SimpleNamespace(status="running", process=proc)
        # The child is allowed to publish readiness before Popen returns to the launcher.
        runtime._write_session(path, replace(record, pid=proc.pid, status="running"))
        return proc

    def request(backend, command):
        sid = backend.session.session_id
        state = states[sid]
        calls.append((sid, command))
        if command == "shutdown":
            state.process.returncode = 0
            return {"shutdown": True}
        assert command == "status"
        return {"status": state.status}

    monkeypatch.setattr(runtime.subprocess, "Popen", popen)
    monkeypatch.setattr(runtime.LocalWorkerBackend, "_request", request)
    monkeypatch.setattr(runtime.secrets, "token_urlsafe", lambda _: "fixture-credential")
    monkeypatch.setattr(runtime, "_worker_pid_gone", lambda pid: all(
        state.process.pid != pid or state.process.returncode is not None for state in states.values()
    ))
    # Avoid the platform socket directory entirely; no Client/Listener is constructed.
    monkeypatch.setattr(runtime, "_worker_address", lambda *_: ("AF_PIPE", "fixture-address"))
    return SimpleNamespace(states=states, calls=calls, popen=popen)


@pytest.mark.parametrize("status", ["running", "paused", "succeeded"])
def test_repeat_cli_start_preserves_live_session_until_explicit_shutdown(tmp_path, workers, status):
    path = _config(tmp_path)
    config = str(path)
    # Even a different config can point at the very same workspace.
    second_config = tmp_path / "another-task.yaml"
    second_config.write_bytes(path.read_bytes())
    session = tmp_path / "work" / "worker-session.json"
    assert worker.execute(config, "start")["status"] == "running"
    sid = runtime._read_session(session).session_id
    workers.states[sid].status = status
    saved = _digest(session)
    before = list(workers.calls)
    with pytest.raises(RuntimeError, match="worker status"):
        worker.execute(str(second_config), "start")
    assert _digest(session) == saved
    assert len(workers.states) == 1
    assert workers.calls == before  # no implicit probe or shutdown
    assert worker.execute(config, "status")["status"] == status
    assert worker.execute(config, "shutdown")["shutdown"] is True
    assert worker.execute(config, "start")["status"] == "running"
    assert runtime._read_session(session).session_id != sid


def test_concurrent_launches_serialize_by_workspace_not_globally(tmp_path, workers, monkeypatch):
    first = _config(tmp_path / "one")
    other = _config(tmp_path / "two")
    entered, release = Event(), Event()
    session = first.parent / "work" / "worker-session.json"

    def hold_first_address(workspace, _sid):
        # The first caller passed the admission check but hasn't published anything.
        # A check-then-write without an OS lock therefore admits BOTH callers.
        if workspace == session.parent and not entered.is_set():
            entered.set()
            assert release.wait(8)
        return "AF_PIPE", "fixture-address"

    monkeypatch.setattr(runtime, "_worker_address", hold_first_address)
    with ThreadPoolExecutor(1) as executor:
        original = executor.submit(worker.execute, str(first), "start")
        try:
            assert entered.wait(8)
            assert not session.exists()
            with pytest.raises((RuntimeError, TimeoutError), match="Worker"):
                worker.execute(str(first), "start")
            assert not session.exists()
            assert worker.execute(str(other), "start")["status"] == "running"
        finally:
            release.set()
        assert original.result(timeout=8)["status"] == "running"
    assert len(workers.states) == 2
    # The launcher's initial "starting" record must not overwrite the child's readiness.
    assert runtime._read_session(session).status == "running"


@pytest.mark.parametrize("contents", [
    '{"auth_token":"fixture-credential"',
    '{"fixture-credential":true}',
])
def test_unreadable_session_is_preserved_and_does_not_disclose_its_contents(tmp_path, workers, contents):
    config = _config(tmp_path)
    session = tmp_path / "work" / "worker-session.json"
    session.parent.mkdir()
    session.write_text(contents, encoding="utf-8")
    saved = _digest(session)
    with pytest.raises(RuntimeError, match="worker-session.json") as excinfo:
        worker.execute(str(config), "start")
    assert "fixture-credential" not in str(excinfo.value)
    assert _digest(session) == saved
    assert not workers.states and not workers.calls


def test_delayed_cleanup_of_retired_handle_does_not_remove_new_session(tmp_path, workers):
    config = _config(tmp_path)
    first = runtime.LocalWorkerBackend()
    first.start(config)
    session = first.session_file
    assert session is not None
    sid = runtime._read_session(session).session_id
    # Two controllers legitimately observe the same session finishing.
    worker.execute(str(config), "shutdown")
    worker.execute(str(config), "start")
    saved = _digest(session)
    first._session_shutdown_requested = True
    assert first.shutdown()["shutdown"] is True
    assert _digest(session) == saved
    assert runtime._read_session(session).session_id != sid


def test_unacknowledged_shutdown_keeps_owned_handle_and_record(tmp_path, workers, monkeypatch):
    backend = runtime.LocalWorkerBackend()
    backend.start(_config(tmp_path))
    path = backend.session_file
    assert path is not None
    saved, handle = _digest(path), backend._process
    monkeypatch.setattr(backend, "_request", lambda _: {"shutdown": False})
    with pytest.raises(RuntimeError, match="未确认关闭"):
        backend.shutdown()
    assert backend._process is handle and _digest(path) == saved


def test_failed_spawn_releases_its_reservation(tmp_path, workers, monkeypatch):
    def missing_program(*_args, **_kwargs):
        raise FileNotFoundError("test worker not installed")

    config = _config(tmp_path)
    monkeypatch.setattr(runtime.subprocess, "Popen", missing_program)
    with pytest.raises(FileNotFoundError):
        worker.execute(str(config), "start")
    assert not (tmp_path / "work" / "worker-session.json").exists()
    monkeypatch.setattr(runtime.subprocess, "Popen", workers.popen)
    assert worker.execute(str(config), "start")["status"] == "running"


def test_only_a_ready_workers_confirmed_exit_can_reclaim_a_stale_record(tmp_path, workers):
    config = str(_config(tmp_path))
    worker.execute(config, "start")
    session = tmp_path / "work" / runtime.WORKER_SESSION_FILENAME
    old = runtime._read_session(session)
    workers.states[old.session_id].process.returncode = 1  # Simulated crash: no shutdown or IPC.
    before = list(workers.calls)
    assert worker.execute(config, "start")["status"] == "running"
    new = runtime._read_session(session)
    assert new.session_id != old.session_id
    assert workers.calls == [*before, (new.session_id, "status")]


@pytest.mark.parametrize("overrides", [
    {"status": "starting", "pid": 0},
    {"status": "starting", "pid": 20000},
    {"status": "succeeded"},
    {"pid": -1},
    {"pid": True},
    {"workspace": "another-workspace"},
    {"family": "AF_INET"},
])
def test_ambiguous_session_refuses_without_any_probe(tmp_path, workers, monkeypatch, overrides):
    config = str(_config(tmp_path))
    worker.execute(config, "start")
    session = tmp_path / "work" / runtime.WORKER_SESSION_FILENAME
    record = runtime._read_session(session)
    runtime._write_session(session, replace(record, **overrides))
    saved = _digest(session)
    before = list(workers.calls)
    monkeypatch.setattr(runtime, "_worker_pid_gone", lambda _: pytest.fail("unverified PID was inspected"))
    with pytest.raises(runtime.WorkerSessionConflictError, match="worker-session.json"):
        worker.execute(config, "start")
    assert _digest(session) == saved and workers.calls == before and len(workers.states) == 1


@pytest.mark.parametrize(("outcome", "gone"), [
    ("absent", True), ("zombie", True), ("running", False), ("access-denied", False), ("no-psutil", False),
])
def test_liveness_probe_is_read_only_and_fails_closed(monkeypatch, outcome, gone):
    class FakeError(Exception):
        pass

    class NoProcessError(FakeError):
        pass

    def process(pid):
        assert pid == 20000
        if outcome == "absent":
            raise NoProcessError
        if outcome == "access-denied":
            raise FakeError
        return SimpleNamespace(status=lambda: outcome)

    module = SimpleNamespace(Process=process, Error=FakeError, NoSuchProcess=NoProcessError, STATUS_ZOMBIE="zombie")
    monkeypatch.setitem(sys.modules, "psutil", None if outcome == "no-psutil" else module)
    assert runtime._worker_pid_gone(20000) is gone


def test_real_cli_json_returns_actionable_conflict_without_credentials(tmp_path, workers, capsys):
    from omnicrawler.cli import main

    args = ["--json", "worker", "start", "-c", str(_config(tmp_path))]
    main(args)
    assert json.loads(capsys.readouterr().out)["status"] == "running"
    with pytest.raises(SystemExit) as stop:
        main(args)
    assert stop.value.code == 1
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert result["ok"] is False and result["error"]["is_retryable"] is False
    assert "worker status" in result["error"]["suggestion"]
    assert "fixture-credential" not in captured.out + captured.err
    assert len(workers.states) == 1
