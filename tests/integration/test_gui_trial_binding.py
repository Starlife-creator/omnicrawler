"""Desktop admission: real file trial, saved GUI snapshot and Worker body, without a live IPC server."""
from __future__ import annotations

from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from omnicrawler.core.config import load_config
from omnicrawler.pipeline_ops.preflight import run_sample
from omnicrawler.runtime.worker_main import WorkerRuntime
from omnicrawler.services.getting_started import create_starter


def _desktop(tmp_path: Path, monkeypatch, edit: str):
    qt = pytest.importorskip("PySide6.QtWidgets")
    from omnicrawler.gui.core.config_serializer import load_yaml, save_yaml
    from omnicrawler.gui.core.workers import SampleRunWorker
    from omnicrawler.gui.delegates.run_controller import RunController
    from omnicrawler.gui.runner.worker_task_runner import WorkerTaskRunner
    from omnicrawler.gui.widgets.toast import ToastManager

    app = qt.QApplication.instance() or qt.QApplication([])
    window = qt.QWidget()
    path = create_starter(tmp_path)
    config = load_yaml(path)
    config.output_formats = ["jsonl", "csv"]
    version = save_yaml(config, path)
    workspace = load_config(path).workspace
    window._config, window._config_path = config, path
    window._project_root = path.parent
    window._omnicrawler_available = True
    window._sample_jobs = []
    window._close_after_background_jobs = False
    window._finish_sample_job = window._sample_jobs.remove
    window._config_delegate = Mock()
    window._config_delegate.saved_version_for.return_value = version
    for name in (
        "_run_btn", "_stop_btn", "_pause_btn", "_log_console", "_task_history", "_task_canvas",
        "_resource_monitor", "_progress_bar", "_progress_url_label", "_elapsed_label", "_set_status", "_nav",
    ):
        setattr(window, name, Mock())
    window._task_canvas.trial_matches_fields.return_value = True
    runner = window._task_runner = WorkerTaskRunner(project_root=path.parent, parent=window)
    controller = window._run_delegate = RunController(window)
    monkeypatch.setattr(ToastManager, "instance", lambda: Mock())
    monkeypatch.setattr(controller, "_ensure_dependencies", lambda: True)
    monkeypatch.setattr(qt.QMessageBox, "warning", lambda *_: pytest.fail("unexpected warning"))
    monkeypatch.setattr(SampleRunWorker, "start", lambda self: self.succeeded.emit(self.work()))
    result = {}

    def child(argv, **_kwargs):
        # Deterministic pause between the backend saving its own synthetic snapshot and the
        # Worker reading it. No real credentials, endpoint or timing-dependent file race.
        saved = runner.config_path
        assert saved and saved.is_relative_to(tmp_path)
        if edit == "changed_disk":
            changed = load_yaml(saved)
            changed.max_pages += 1
            save_yaml(changed, saved)
        worker = WorkerRuntime(Path(argv[-1]))
        worker._execute()
        result.update(worker.state)
        return SimpleNamespace(pid=1)

    monkeypatch.setattr("omnicrawler.runtime.execution_backend.subprocess.Popen", child)
    monkeypatch.setattr(runner._backend, "status", lambda: result)
    try:
        controller.start_sample_run(1)
        window._sample_jobs.clear()
        assert window._task_canvas.set_trial_result.call_args.args[0] is True
        accepted = workspace / "preflight_acceptance.json"
        fingerprint = sha256(accepted.read_bytes()).hexdigest()
        if edit == "new_trial":
            assert run_sample(load_config(path), pages=1)["ok"]
            assert sha256(accepted.read_bytes()).hexdigest() != fingerprint
        elif edit == "stale_receipt":
            accepted.write_bytes(accepted.read_bytes() + b"\n")
        elif edit == "local_input":
            data = path.parent / "items.json"
            data.write_bytes(data.read_bytes() + b"\n")
        elif edit == "incremental_only":
            config.incremental = False
            config.passthrough["incremental"] = {"skip_unchanged": False}
        elif edit == "new_budget":
            config.max_pages += 1
        elif edit == "format":
            config.output_formats = ["csv"]
        elif edit == "monitor":
            config.monitor_same_url = not config.monitor_same_url
            config.incremental = config.monitor_same_url
        previous = workspace / "output" / "records.csv"
        previous.parent.mkdir(exist_ok=True)
        previous.write_bytes(b"previous")
        controller.run_task()
        assert result, "the test must reach the real Worker execution body"
        return result, previous
    finally:
        runner._poller.stop()
        if timer := getattr(window, "_task_elapsed_timer", None):
            timer.stop()
        window.deleteLater()
        app.processEvents()


@pytest.mark.parametrize("edit", ["changed_disk", "new_budget", "stale_receipt", "new_trial",
                                  "local_input", "incremental_only"])
def test_accepted_desktop_input_must_still_match_before_execution(tmp_path, monkeypatch, edit):
    result, previous = _desktop(tmp_path, monkeypatch, edit)
    assert result["status"] == "failed"
    assert not result.get("run_id")
    assert previous.read_bytes() == b"previous"
    assert not (previous.parents[1] / "state.sqlite3").exists()


@pytest.mark.parametrize(("edit", "scope"), [("none", "exact"), ("format", "delivery"), ("monitor", "monitor")])
def test_accepted_desktop_binding_is_not_a_global_run_flag(tmp_path, monkeypatch, edit, scope):
    result, previous = _desktop(tmp_path, monkeypatch, edit)
    assert result["status"] == "succeeded" and result["records"] == 3
    assert result["execution"]["bound_to_trial"] is (scope == "exact")
    assert result["execution"]["desktop_trial_scope"] == scope
    assert previous.read_bytes() != b"previous"


def test_optional_desktop_trial_preserves_ordinary_worker_session(tmp_path):
    import json

    from omnicrawler.runtime.execution_backend import WorkerSession, _read_session, _write_session

    path = tmp_path / "synthetic.json"
    original = WorkerSession("test", "task", "work", "", "", "", 0, "starting", "")
    _write_session(path, original)
    record = json.loads(path.read_bytes())
    assert "desktop_trial" not in record and _read_session(path) == original
    for invalid in (None, {"snapshot_sha256": ""}, {"switches": [0] * 8}):
        record["desktop_trial"] = invalid
        path.write_text(json.dumps(record), encoding="utf-8")
        with pytest.raises(ValueError):
            _read_session(path)


def test_resume_with_desktop_trial_preserves_existing_snapshot(tmp_path, monkeypatch):
    qt = pytest.importorskip("PySide6.QtWidgets")
    from omnicrawler.gui.core.config_model import CrawlConfig
    from omnicrawler.gui.runner.worker_task_runner import WorkerTaskRunner
    from omnicrawler.pipeline_ops.desktop_trial import DesktopTrial

    app = qt.QApplication.instance() or qt.QApplication([])
    runner = WorkerTaskRunner(project_root=tmp_path)
    launch = Mock(side_effect=AssertionError("invalid start"))
    monkeypatch.setattr(runner._backend, "start", launch)
    config = CrawlConfig(project_name="saved", created_at="2026-01-02T03:04:05",
                         seed_urls=["https://example.invalid/"])
    saved = tmp_path / "configs" / "saved_2026-01-02_03-04-05.yaml"
    saved.parent.mkdir()
    original = b"project: {name: previous}\n"
    saved.write_bytes(original)
    witness = DesktopTrial("1" * 32, "2" * 64, "3" * 64, (False,) * 8)
    assert not runner.start(config, resume=True, desktop_trial=witness)
    launch.assert_not_called()
    assert saved.read_bytes() == original
    app.processEvents()
