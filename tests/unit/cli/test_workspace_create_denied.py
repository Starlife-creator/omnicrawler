"""Only denial of the configured workspace mkdir has the new run diagnosis."""

from __future__ import annotations

import errno
import json
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from omnicrawler.cli import _main
from omnicrawler.pipeline.core import Pipeline
from omnicrawler.services.application_service import ApplicationService

_REASON = "workspace_create_denied"
_PRIVATE_DETAIL = "private OS permission detail"


def _task(tmp_path: Path) -> tuple[Path, Path, Path]:
    source = tmp_path / "source.json"
    source.write_text('[{"id": "fixture", "value": 0}]', encoding="utf-8")
    workspace = tmp_path / "workspace-path-must-not-be-disclosed"
    task = tmp_path / "task.json"
    task.write_text(json.dumps({
        "project": {"name": "workspace-errors", "workspace": workspace.name, "root": "."},
        "source": {"kind": "file", "local_files": [source.name]},
        "egress": {"enabled": False},
        "ai": {"mode": "disabled"},
        "extract": {"json": {"rows_path": "$[*]", "fields": {"id": "id", "value": "value"}}},
        "crawl": {"concurrency": 1, "max_pages": 1, "max_requests": 1},
        "outputs": {"jsonl": True, "csv": True, "xlsx": False},
    }), encoding="utf-8")
    return task, workspace, source


@pytest.fixture
def run_events(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    emit = ApplicationService._emit

    def capture(service: ApplicationService, category: str, name: str, payload: dict[str, Any]) -> None:
        if category == "stage" and name in {"run_started", "run_finished"}:
            events.append((name, payload))
        emit(service, category, name, payload)

    monkeypatch.setattr(ApplicationService, "_emit", capture)
    # In-process CLI invocation; leave pytest's own handlers and file logs alone.
    monkeypatch.setattr(_main, "configure_logging", Mock())
    return events


def _failure(
    task: Path, capsys: pytest.CaptureFixture[str], *, json_output: bool = True,
) -> tuple[str, str]:
    args = ["--json"] if json_output else []
    with pytest.raises(SystemExit) as caught:
        _main.main([*args, "run", "-c", str(task)])
    assert caught.value.code == 1
    output = capsys.readouterr()
    return output.out, output.err


@pytest.mark.parametrize("json_output", [False, True])
def test_workspace_permission_requires_change_before_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    run_events: list[tuple[str, dict[str, Any]]], json_output: bool,
) -> None:
    task, workspace, _ = _task(tmp_path)
    mkdir = Path.mkdir
    attempted: list[tuple[bool, bool]] = []

    def deny_workspace(path: Path, mode: int = 0o777, parents: bool = False, exist_ok: bool = False) -> None:
        if path == workspace:
            attempted.append((parents, exist_ok))
            raise PermissionError(errno.EACCES, _PRIVATE_DETAIL, str(path))
        mkdir(path, mode, parents, exist_ok)

    monkeypatch.setattr(Path, "mkdir", deny_workspace)
    reached_pipeline_run = Mock(side_effect=AssertionError("must not begin a pipeline run"))
    monkeypatch.setattr(Pipeline, "run", reached_pipeline_run)
    stdout, stderr = _failure(task, capsys, json_output=json_output)
    assert attempted == [(True, True)]
    reached_pipeline_run.assert_not_called()
    assert not workspace.exists()

    assert str(workspace) not in stdout + stderr
    assert _PRIVATE_DETAIL not in stdout + stderr
    assert [name for name, _ in run_events] == ["run_started", "run_finished"]
    assert run_events[-1][1] == {
        **run_events[0][1], "status": "failed", "failure_stage": "workspace_create", "reason": _REASON,
    }
    if json_output:
        payload = json.loads(stdout)
        assert payload["ok"] is False and payload["exit_code"] == 1
        assert payload["error"]["type"] == "WorkspaceCreateDeniedError"
        assert payload["error"]["reason"] == _REASON
        assert payload["error"]["is_retryable"] is False
        assert "修正后再重试" in payload["error"]["suggestion"]
    else:
        assert not stdout
        assert "创建工作区" in stderr
        assert "修正后再重试" in stderr


def test_file_at_workspace_keeps_file_exists(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], run_events: list[tuple[str, dict[str, Any]]],
) -> None:
    task, workspace, _ = _task(tmp_path)
    workspace.write_bytes(b"leave existing file unchanged")
    stdout, _ = _failure(task, capsys)
    assert json.loads(stdout)["error"]["type"] == "FileExistsError"
    assert json.loads(stdout)["error"]["reason"] is None
    assert workspace.read_bytes() == b"leave existing file unchanged"
    assert run_events[-1][1] == {**run_events[0][1], "status": "unknown"}


def test_permission_denied_while_reading_after_init_keeps_original_classification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    run_events: list[tuple[str, dict[str, Any]]],
) -> None:
    task, workspace, source = _task(tmp_path)
    read = Path.read_bytes

    def deny_source_read(path: Path) -> bytes:
        if path == source:
            raise PermissionError(errno.EACCES, _PRIVATE_DETAIL, str(path))
        return read(path)

    def read_during_run(_pipeline: Pipeline, **_kwargs: Any) -> bytes:
        return source.read_bytes()

    monkeypatch.setattr(Path, "read_bytes", deny_source_read)
    monkeypatch.setattr(Pipeline, "run", read_during_run)
    stdout, _ = _failure(task, capsys)
    error = json.loads(stdout)["error"]
    assert error["type"] == "PermissionError"
    assert error["reason"] is None and error["is_retryable"] is True
    assert (workspace / "state.sqlite3").is_file()
    assert run_events[-1][1] == {**run_events[0][1], "status": "unknown"}


def test_existing_writable_workspace_keeps_success(
    tmp_path: Path, run_events: list[tuple[str, dict[str, Any]]],
) -> None:
    task, workspace, _ = _task(tmp_path)
    workspace.mkdir()
    result = ApplicationService(task).run()
    assert result["status"] == "succeeded"
    assert result["responses"] == 1 and result["records"] == 1
    assert (workspace / "state.sqlite3").is_file()
    assert run_events[-1][1] == {**run_events[0][1], "status": "succeeded"}
