"""Real desktop controls against an in-process worker command loop; no task or network."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

pytest.importorskip("PySide6")
from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QHBoxLayout, QLabel, QMainWindow, QProgressBar, QWidget

from omnicrawler.gui.core.run_states import state_label
from omnicrawler.gui.delegates.run_controller import RunController
from omnicrawler.gui.i18n import _
from omnicrawler.gui.runner.worker_task_runner import WorkerTaskRunner
from omnicrawler.gui.widgets.status_indicator import StatusIndicator
from omnicrawler.runtime import worker_main


class _LocalControlTransport:
    """Only IPC and the crawl thread are replaced. Dispatch, commands and files are real."""

    def __init__(self, root, monkeypatch):
        workspace = root / "work"
        workspace.mkdir()
        config = root / "task.yaml"
        config.write_text(json.dumps({"project": {"name": "local", "workspace": str(workspace)},
                                      "source": {"kind": "file", "local_files": ["fixture.txt"]}}), encoding="utf-8")
        (root / "fixture.txt").write_text("a local fixture", encoding="utf-8")
        self.session_file = workspace / "worker-session.json"
        self.session = SimpleNamespace(session_id="test-session", config_path=str(config),
                                       workspace=str(workspace), pid=None)
        monkeypatch.setattr(worker_main, "_read_session", lambda _: self.session)
        self.worker = worker_main.WorkerRuntime(self.session_file)
        self.worker.state["status"] = "running"
        self.commands = []

    def _request(self, name):
        self.commands.append(name)
        reply = self.worker._handle({"command": name})
        if not reply["ok"]:
            raise RuntimeError(reply["error"])
        return reply["result"]

    def attach(self, path):
        assert path == self.session_file
        return self.status()

    def status(self):
        return self._request("status")

    def pause(self):
        return self._request("pause")

    def resume(self):
        return self._request("resume")

    def stop(self):
        return self._request("stop")


@pytest.fixture
def monitor(qapp, tmp_path, monkeypatch):
    # Mount the actual toolbar + monitor controls and status widgets without creating
    # unrelated market, chart and editor pages. No fake signals or worker callbacks.
    window = QMainWindow()
    transport = _LocalControlTransport(tmp_path, monkeypatch)
    runner = window._task_runner = WorkerTaskRunner(project_root=tmp_path, parent=window)
    runner._backend = transport
    window._request_run = lambda: None
    controller = window._run_delegate = RunController(window)
    window._run_btn, window._stop_btn, window._pause_btn = toolbar_buttons = controller.make_controls()
    toolbar = window.addToolBar("controls")
    for button in toolbar_buttons:
        toolbar.addWidget(button)
    page = QWidget(window)
    layout = QHBoxLayout(page)
    controls = controller.make_controls(monitor=True)
    for button in controls:
        layout.addWidget(button)
    window.setCentralWidget(page)
    window._status_indicator, window._monitor_status = StatusIndicator(window), StatusIndicator(page)
    window._status_text, window._monitor_status_text = QLabel(window), QLabel(page)
    window._progress_bar = QProgressBar(page)
    window._task_elapsed_timer = window._task_start_time = None
    window._config = SimpleNamespace(task_id="task", download=SimpleNamespace(output_dir="artifacts"))
    window._task_history = SimpleNamespace(update_record=lambda *a, **kw: None)
    window._auto_load_results = lambda *args: None
    window._resource_monitor = SimpleNamespace(set_pid=lambda pid: None)
    runner.state_changed.connect(controller.on_task_state_changed)
    try:
        yield window, transport, controls
    finally:
        runner._poller.stop()
        window.close()
        window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        qapp.processEvents()


def _assert_controls(window, controls, state, enabled):
    assert window._task_runner.state == window._status_indicator.state == window._monitor_status.state == state
    assert window._status_text.text() == window._monitor_status_text.text() == state_label(state)
    for buttons in ((window._run_btn, window._stop_btn, window._pause_btn), controls):
        assert tuple(button.isEnabled() for button in buttons) == enabled
        assert buttons[2].text() == (_("▶ 继续") if state == "paused" else _("Ⅱ 暂停"))


def test_controls_follow_confirmed_commands_across_polls_and_terminal_outcome(monitor):
    window, backend, controls = monitor
    runner = window._task_runner
    window._run_delegate.attach(backend.session_file)
    window._pause_btn.click()
    assert backend.status()["control"]["paused"] is True
    # The worker's top-level status deliberately *remains running* while paused.
    assert backend.status()["status"] == "running"
    runner._poller.timeout.emit()
    _assert_controls(window, controls, "paused", (False, True, True))
    controls[2].click()
    runner._poller.timeout.emit()
    _assert_controls(window, controls, "running", (False, True, True))
    controls[1].click()
    runner._poller.timeout.emit()
    _assert_controls(window, controls, "stopping", (False, False, False))
    window._run_delegate.stop_task()  # Also used by the global shortcut.
    assert backend.commands.count("stop") == 1
    backend.worker.state["status"] = "cancelled"  # The actual outcome outranks old controls.
    runner._poller.timeout.emit()
    _assert_controls(window, controls, "cancelled", (True, False, False))
    assert not runner._poller.isActive()


@pytest.mark.parametrize(("command", "state", "enabled"), [("pause", "paused", (False, True, True)),
                                                            ("stop", "stopping", (False, False, False))])
def test_fresh_attachment_renders_existing_control_state(monitor, command, state, enabled):
    window, backend, controls = monitor
    controls[1].click()  # An idle monitor must never issue a command.
    assert backend.commands == []
    getattr(backend, command)()  # Another client previously issued the command.
    window._run_delegate.attach(backend.session_file)
    _assert_controls(window, controls, state, enabled)
    window._task_runner._poller.timeout.emit()
    _assert_controls(window, controls, state, enabled)


def test_rejected_controls_remain_retryable_in_both_places(monitor, monkeypatch):
    window, backend, controls = monitor
    window._run_delegate.attach(backend.session_file)
    messages = []
    window._task_runner.log_line.connect(lambda text, level: messages.append((text, level)))

    def reject():
        raise RuntimeError("fixture command rejected")

    monkeypatch.setattr(backend.worker.service, "pause", reject)
    controls[2].click()
    _assert_controls(window, controls, "running", (False, True, True))
    monkeypatch.setattr(backend.worker.service, "stop", reject)
    window._stop_btn.click()
    _assert_controls(window, controls, "running", (False, True, True))
    assert len([text for text, level in messages if level == "error" and "fixture command rejected" in text]) == 2


def test_pause_reply_cannot_overwrite_another_clients_stop(monitor):
    window, backend, controls = monitor
    window._run_delegate.attach(backend.session_file)
    stopped = backend.stop()  # Not yet polled by this window.
    assert stopped["stop_requested"] is True and stopped["paused"] is False
    controls[2].click()
    assert backend.commands[-1] == "pause"  # The stale GUI really sent its command.
    assert backend.status()["control"] == stopped  # A late pause cannot mutate the stop.
    _assert_controls(window, controls, "stopping", (False, False, False))
    window._task_runner._poller.timeout.emit()
    _assert_controls(window, controls, "stopping", (False, False, False))
