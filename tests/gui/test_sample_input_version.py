from __future__ import annotations

from hashlib import sha256
from pathlib import Path
from unittest.mock import Mock

import pytest


def test_sample_worker_parses_only_the_confirmed_version(tmp_path: Path, monkeypatch) -> None:
    qt = pytest.importorskip("PySide6.QtWidgets")
    from omnicrawler.gui.core.workers import SampleRunWorker
    from omnicrawler.pipeline_ops import preflight

    app = qt.QApplication.instance() or qt.QApplication([])
    assert app is not None
    path = tmp_path / "task.yaml"
    seeds = b"source: {seeds: [https://example.com/]}\n"
    baseline = b"project: {name: Confirmed, workspace: trial-work}\n" + seeds
    changed = b"project: {name: Other, workspace: other-work}\n" + seeds
    digest = sha256(baseline).hexdigest()

    path.write_bytes(changed)
    with pytest.raises(ValueError, match="版本|改变"):
        SampleRunWorker(path, 1, expected_sha256=digest)
    assert list(tmp_path.iterdir()) == [path]

    path.write_bytes(baseline)
    worker = SampleRunWorker(path, 1, expected_sha256=digest)
    path.write_bytes(changed)
    observed = []

    def check_input(config, *, pages, should_stop=None):
        observed.append((config.workspace.name, pages, callable(should_stop), should_stop()))
        return {"ok": True}

    monkeypatch.setattr(preflight, "run_sample", check_input)
    assert worker.work() == {"ok": True}
    assert observed == [("trial-work", 1, True, False)]
    assert not worker.input_version_current()


def test_controller_rejects_changed_disk_before_and_after_trial(tmp_path: Path, monkeypatch) -> None:
    qt = pytest.importorskip("PySide6.QtWidgets")
    from omnicrawler.gui.core.config_serializer import load_yaml
    from omnicrawler.gui.core.workers import SampleRunWorker
    from omnicrawler.gui.delegates.config_manager import ConfigManager
    from omnicrawler.gui.delegates.run_controller import RunController
    from omnicrawler.gui.widgets.toast import ToastManager

    app = qt.QApplication.instance() or qt.QApplication([])
    assert app is not None
    window = qt.QWidget()
    window._autosave = None
    window._yaml_editor = None
    window._sample_jobs = []
    window._close_after_background_jobs = False
    window._task_canvas = Mock()
    window._finish_sample_job = Mock()
    window._config_delegate = ConfigManager(window)
    path = tmp_path / "task.yaml"
    baseline = b"project: {name: Current, workspace: trial-work}\nsource: {seeds: [https://example.com/]}\n"
    changed = baseline.replace(b"Current", b"External")
    path.write_bytes(baseline)
    window._config_delegate.activate_document(load_yaml(path), path)
    start = Mock()
    monkeypatch.setattr(SampleRunWorker, "start", start)
    monkeypatch.setattr(ToastManager, "instance", lambda: Mock())
    controller = RunController(window)
    try:
        path.write_bytes(changed)
        controller.start_sample_run(1)
        start.assert_not_called()
        assert window._task_canvas.set_trial_result.call_args.args[0] is False

        path.write_bytes(baseline)
        controller.start_sample_run(1)
        start.assert_called_once()
        worker = window._sample_jobs[-1]
        result = {"ok": True, "sample": {"accepted": True, "processed": 1, "records": 1, "status": "succeeded"}}
        worker.succeeded.emit(result)
        assert window._task_canvas.set_trial_result.call_args.args[0] is True

        path.write_bytes(changed)
        worker.succeeded.emit(result)
        args = window._task_canvas.set_trial_result.call_args.args
        assert args[0] is False and args[2] is None
        worker.failed.emit("Old failure")
        args = window._task_canvas.set_trial_result.call_args.args
        assert args[0] is False and args[2] is None
        assert "Old failure" not in args[1]
    finally:
        window.close()
        app.processEvents()


def test_cancel_and_timeout_keep_previous_accepted_trial(tmp_path: Path, monkeypatch) -> None:
    qt = pytest.importorskip("PySide6.QtWidgets")
    from omnicrawler.gui.core.config_serializer import load_yaml
    from omnicrawler.gui.core.workers import SampleRunWorker
    from omnicrawler.gui.delegates.config_manager import ConfigManager
    from omnicrawler.gui.delegates.run_controller import RunController
    from omnicrawler.gui.widgets.toast import ToastManager

    app = qt.QApplication.instance() or qt.QApplication([])
    assert app is not None
    window = qt.QWidget()
    window._autosave = None
    window._yaml_editor = None
    window._project_root = tmp_path
    window._sample_jobs = []
    window._close_after_background_jobs = False
    window._task_canvas = Mock()
    window._task_canvas.trial_matches_fields.return_value = True
    window._finish_sample_job = Mock()
    window._config_delegate = ConfigManager(window)
    path = tmp_path / "task.yaml"
    path.write_bytes(b"project: {name: Current, workspace: trial-work}\nsource: {seeds: [https://example.com/]}\n")
    window._config_delegate.activate_document(load_yaml(path), path)
    workspace = (tmp_path / Path(window._config.workspace).expanduser()).resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    acceptance = workspace / "preflight_acceptance.json"
    sample_path = workspace / "preflight_sample.json"
    old_acceptance = b'{"decision":"matched","run_id":"old"}'
    old_sample = b'{"records":1}'
    acceptance.write_bytes(old_acceptance)
    sample_path.write_bytes(old_sample)
    start = Mock()
    monkeypatch.setattr(SampleRunWorker, "start", start)
    monkeypatch.setattr(ToastManager, "instance", lambda: Mock())
    controller = RunController(window)
    previous = Mock()
    previous.acceptance_sha256 = sha256(old_acceptance).hexdigest()
    try:
        controller._desktop_trial = previous
        controller.start_sample_run(1)
        assert controller._desktop_trial is None
        worker = window._sample_jobs[-1]
        request = Mock()
        monkeypatch.setattr(worker, "requestInterruption", request)
        controller.cancel_sample_run()
        request.assert_called_once()
        acceptance.write_bytes(b'{"decision":"pending"}')
        sample_path.write_bytes(b'{"records":2}')
        worker.interrupted.emit()
        assert controller._desktop_trial is previous
        assert acceptance.read_bytes() == old_acceptance
        assert sample_path.read_bytes() == old_sample
        assert "取消" in window._task_canvas.note_trial_outcome.call_args.args[0]

        window._sample_jobs.clear()
        controller._desktop_trial = previous
        controller.start_sample_run(1)
        worker = window._sample_jobs[-1]
        acceptance.write_bytes(b'{"decision":"pending"}')
        worker.succeeded.emit({"ok": False, "sample": {
            "decision": "timed_out", "status": "timed_out", "accepted": False,
            "processed": 1, "records": 0,
        }})
        assert controller._desktop_trial is previous
        assert acceptance.read_bytes() == old_acceptance
        assert "超时" in window._task_canvas.note_trial_outcome.call_args.args[0]

        window._sample_jobs.clear()
        controller._desktop_trial = previous
        controller.start_sample_run(1)
        worker = window._sample_jobs[-1]
        worker.failed.emit("只读试跑不能提交数据、登录或使用写操作例外。请提供只读样本。")
        args = window._task_canvas.set_trial_result.call_args
        assert args.args[0] is False and args.args[2]["decision"] == "login_required"
        assert "登录" in args.args[1]
    finally:
        window.close()
        app.processEvents()
