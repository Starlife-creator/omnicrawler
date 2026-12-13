from __future__ import annotations

import threading
import time

import pytest

pytest.importorskip("PySide6")
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

from omnicrawler.gui.views import task_tools as tools
from omnicrawler.services.task_tools import repair_binding


@pytest.fixture
def dialog(tmp_path):
    app = QApplication.instance() or QApplication([])
    parent = QWidget()
    config = tmp_path / "task.yaml"
    config.write_text("project: {name: tools, workspace: work}\nsource: {kind: static_html, seeds: [https://example.test/]}\n", encoding="utf-8")
    state = {"path": config, "token": "saved", "reloads": 0}
    def reload_config():
        state["reloads"] += 1
    window = tools.TaskToolsDialog(config, lambda: state["path"], lambda: state["token"], reload_config, parent)
    yield window, state
    if window._worker is not None:
        window._worker.requestInterruption()
        assert window._worker.wait(5000)
        QTest.qWait(50)
    window.close()
    parent.close()
    app.processEvents()


def test_selection_is_explicit_and_ai_is_opt_in(dialog, monkeypatch):
    window, _ = dialog
    calls = []
    monkeypatch.setattr(window, "_launch", lambda *args: calls.append(args))
    assert window.tabs.count() == 9 and not window.use_ai.isChecked()
    window._analyze()
    window._retry()
    assert not calls
    window._done("sources", {}, {"sources": [{"id": "chosen", "path": "chosen.pdf"},
        {"id": "private", "path": "private.pdf"}], "manifest_sha256": "verified"})
    assert window._checked(window.sources) == []
    window.sources.item(0).setCheckState(Qt.CheckState.Checked)
    window._analyze()
    assert not calls
    window.manifest.setText("manifest.json")
    window.report_output.setText("report")
    window._analyze()
    assert calls[0][0] == "analyze"
    assert calls[0][1]["selected_ids"] == ["chosen"] and calls[0][1]["use_ai"] is False
    assert calls[0][1]["manifest_sha256"] == "verified"


def test_authentication_failure_cannot_be_retried(dialog, monkeypatch):
    window, _ = dialog
    calls = []
    monkeypatch.setattr(window, "_launch", lambda *args: calls.append(args))
    monkeypatch.setattr(window, "_confirm", lambda: True)
    window._done("failures", {}, {"failures": [{"fingerprint": "auth", "url": "https://example.test/", "reason": "session_expired"},
        {"fingerprint": "selected", "url": "https://example.test/item", "reason": "request_failed"}]})
    assert not window.failures.item(0).flags() & Qt.ItemFlag.ItemIsEnabled
    window.failures.item(0).setCheckState(Qt.CheckState.Checked)
    window.failures.item(1).setCheckState(Qt.CheckState.Checked)
    window._retry()
    assert calls == [("retry", {"fingerprints": ["selected"], "confirmed": True})]


def test_declared_reference_can_be_previewed_and_repaired(dialog, tmp_path, monkeypatch):
    window, _state = dialog
    target = tmp_path / "imported.yaml"
    target.write_text("project: {name: imported, task_id: stable, workspace: imported-work}\n"
                      "source: {seeds: [https://example.org]}\n"
                      "plugins: {workspace_paths: [{pointer: /custom/input, kind: file}]}\n"
                      "custom: {input: missing.txt}\n", encoding="utf8")
    source = tmp_path / "replacement.txt"
    source.write_text("proof")
    window.reference_config.setText(str(target))
    def wait():
        deadline = time.monotonic() + 10
        app = QApplication.instance()
        while window._worker is not None and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(.01)
        assert window._worker is None
    window._launch("references:inspect", {"config": str(target)})
    wait()
    assert window.reference_field.currentData()["field"] == "/custom/input"
    window.reference_source.setText(str(source))
    window._launch("references:preview", window._reference_arguments())
    wait()
    assert window._reference_plan["binding"]
    monkeypatch.setattr(tools.QMessageBox, "question", lambda *_: tools.QMessageBox.StandardButton.Yes)
    window._apply_reference()
    wait()
    assert window._report_path.endswith(".yaml") and "repaired-" in window._report_path
    assert target.read_text(encoding="utf8").endswith("custom: {input: missing.txt}\n")


def test_changed_task_blocks_dispatch_and_stale_reload(dialog):
    window, state = dialog
    state["token"] = "edited"
    window._launch("failures", {})
    assert window._worker is None
    window._done("repair:apply", {}, {"status": "applied"})
    assert state["reloads"] == 0
    state["token"] = "saved"
    state["path"] = None
    window._done("repair:rollback", {}, {"status": "rolled_back"})
    assert state["reloads"] == 0


def test_candidate_change_requires_new_preview(dialog, tmp_path, monkeypatch):
    window, _ = dialog
    evidence, candidate = tmp_path / "evidence.json", tmp_path / "candidate.json"
    evidence.write_text("{}")
    candidate.write_text("{}")
    window.evidence.setText(str(evidence))
    window.candidate.setText(str(candidate))
    binding = repair_binding(evidence, candidate)[0]
    window._done("repair:preview", {}, {"status": "preview", "preview_binding": binding,
        "candidates": [{"candidate": {"field": "title", "old_rule": ".old", "new_rule": ".new"},
                        "comparison": {"improves_safely": True}}]})
    assert window._preview_binding == binding
    calls = []
    monkeypatch.setattr(window, "_launch", lambda *args: calls.append(args))
    monkeypatch.setattr(window, "_confirm", lambda: True)
    candidate.write_text('{"edited": true}')
    window._repair("apply")
    assert not calls


def test_close_waits_for_worker_and_is_idempotent(dialog, monkeypatch):
    window, state = dialog
    entered, release = threading.Event(), threading.Event()
    def work(action):
        entered.set()
        assert release.wait(5)
        return {"status": "applied"}
    monkeypatch.setattr(tools, "execute", work)
    window.show()
    window._launch("repair:apply", {})
    worker = window._worker
    try:
        assert entered.wait(5)
        window.reject()
        window.reject()
        assert worker is not None and worker.isRunning() and window.isVisible()
        assert window._close_pending and worker.isInterruptionRequested()
    finally:
        release.set()
        assert worker is not None and worker.wait(5000)
        QTest.qWait(100)
    assert window._worker is None and not window.isVisible()
    assert state["reloads"] == 0


def test_failed_worker_restores_controls(dialog, monkeypatch):
    window, state = dialog
    def work(action):
        raise ValueError("injected failure")
    monkeypatch.setattr(tools, "execute", work)
    window._launch("failures", {})
    worker = window._worker
    assert worker is not None and worker.wait(5000)
    QTest.qWait(100)
    assert window._worker is None and window.tabs.isEnabled()
    assert "injected failure" in window.result_view.toPlainText() and state["reloads"] == 0


def test_component_requires_review_and_confirmation_and_clears_changed_package(dialog, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    window, _ = dialog
    calls = []
    monkeypatch.setattr(window, "_launch", lambda *args: calls.append(args))
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)
    window._manage_component("import")
    assert calls == []
    window.component_package.setText("reviewed.ocp")
    window._done("components:inspect", {"package": "reviewed.ocp"}, {
        "component": {"name": "ocr", "version": "1.0", "purpose": "中文OCR", "disk_bytes": 123,
                      "uninstall_impact": "扫描页不可用"}, "compatible": True,
        "package_sha256": "reviewed", "registry_sha256": "state"})
    assert "扫描页不可用" in window.component_details.toPlainText()
    window._manage_component("import")
    assert calls[0][0] == "components:import"
    assert calls[0][1]["package_sha256"] == "reviewed"
    window.component_package.setText("changed.ocp")
    window._manage_component("import")
    assert len(calls) == 1


def test_component_inspection_cannot_rebind_old_install_list(dialog, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    window, _ = dialog
    calls = []
    monkeypatch.setattr(window, "_launch", lambda *args: calls.append(args))
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)
    window._done("components:list", {}, {"components": [{"name": "ocr", "version": "1.0"}], "registry_sha256": "old"})
    window.components.setCurrentRow(0)
    window.component_package.setText("new.ocp")
    window._done("components:inspect", {"package": "new.ocp"}, {"component": {"name": "ocr", "version": "2.0"},
        "compatible": True, "package_sha256": "new-package", "registry_sha256": "new-state"})
    window._manage_component("uninstall")
    assert calls[0][1]["registry_sha256"] == "old"


def test_workspace_import_requires_explicit_destination_and_confirmation(dialog, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    window, _ = dialog
    calls = []
    monkeypatch.setattr(window, "_launch", lambda *args: calls.append(args))
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)
    window._import_workspace()
    assert not calls
    window.workspace_package.setText("reviewed.zip")
    window.workspace_destination.setText("new workspace")
    window._import_workspace()
    assert calls == [("workspace:import", {"target": "reviewed.zip", "destination": "new workspace", "confirmed": True})]
    window._done("workspace:import", {}, {"config": "new workspace/config.yaml", "unresolved_references": [{"reason": "missing"}]})
    assert "1" in window.result_view.toPlainText()
    assert window.open_report.isEnabled()


def test_forced_deletion_waits_for_owned_task_worker(tmp_path, monkeypatch):
    import shiboken6
    from PySide6.QtCore import QCoreApplication, QEvent

    app = QApplication.instance() or QApplication([])
    parent = QWidget()
    config = tmp_path / "task.yaml"
    config.write_text("project: {name: lifecycle}\n")
    window = tools.TaskToolsDialog(config, lambda: config, lambda: "saved", lambda: None, parent)
    entered, release = threading.Event(), threading.Event()
    def work(action):
        entered.set()
        assert release.wait(5)
        return {"components": [], "registry_sha256": "state"}
    monkeypatch.setattr(tools, "execute", work)
    window._launch("components:list", {})
    worker = window._worker
    try:
        assert entered.wait(5)
        window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert shiboken6.isValid(window)
        assert worker.isInterruptionRequested()
    finally:
        release.set()
        assert worker.wait(5000)
        app.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert not shiboken6.isValid(window)
    parent.close()


def test_task_identity_ignores_serializer_time_and_does_not_mutate_model(monkeypatch):
    from omnicrawler.gui.core import config_serializer
    from omnicrawler.gui.core.config_model import CrawlConfig
    calls = []
    model = CrawlConfig()
    def serialize(config):
        calls.append(config)
        config.project_name = "mutated copy"
        return f"# generated {len(calls)}\nproject: {{name: stable}}\n"
    monkeypatch.setattr(config_serializer, "to_yaml", serialize)
    assert tools._config_token(model) == tools._config_token(model)
    assert all(config is not model for config in calls)
    assert model.project_name != "mutated copy"


def test_workflow_stage_selection_shows_diagnostic_guidance(dialog):
    window, _state = dialog
    window._launch("workflow", {})
    worker = window._worker
    assert worker is not None and worker.wait(5000)
    QTest.qWait(100)
    assert window.workflow_steps.count() >= 4
    window.workflow_steps.setCurrentRow(window.workflow_steps.count() - 1)
    assert "交付" in window.workflow_details.toPlainText()
    assert "尚无试跑" in window.result_view.toPlainText()


def test_record_notice_retry_requires_selection_and_preserves_task_binding(dialog, monkeypatch):
    window, state = dialog
    calls = []
    monkeypatch.setattr(window, "_launch", lambda *args: calls.append(args))
    monkeypatch.setattr(window, "_confirm", lambda: True)
    window._retry_notifications()
    assert calls == []
    window._done("notifications:report", {}, {"enabled": True, "deliveries": [
        {"event_id": "failed", "status": "retrying", "attempts": 1},
        {"event_id": "done", "status": "submitted", "attempts": 1},
    ]})
    window.notifications.item(0).setCheckState(Qt.CheckState.Checked)
    window.notifications.item(1).setCheckState(Qt.CheckState.Checked)
    window._retry_notifications()
    assert calls == [("notifications:retry", {"event_ids": ["failed"], "confirmed": True})]
    state["token"] = "edited"
    window._done("notifications:retry", {}, {"enabled": True, "deliveries": []})
    assert window.notifications.count() == 2


def test_formal_sender_does_not_mix_proofs_or_rebind_after_confirmation(dialog, tmp_path, monkeypatch):
    window, state = dialog
    window.show()
    calls = []
    monkeypatch.setattr(window, "_launch", lambda *args: calls.append(args))
    window.template_id.setText("user/cursor")
    window.template_output.setText(str(tmp_path / "new.yaml"))
    window.proof.setText("sample.json")
    window._capture(formal=False)
    assert calls.pop() == ("capture", {"proof": "sample.json", "output": window.template_output.text(),
                                      "template_id": "user/cursor"})
    # Formal never falls back to the trial path, nor vice versa.
    window._capture(formal=True)
    window.formal_run_id.setText("a" * 32)
    window._capture(formal=True)
    window._capture(formal=False)
    assert not calls
    window.proof.clear()
    answers = iter([None, window.formal_run_id, window.template_id, window.proof, window.template_output])

    def decide(box):
        assert box.defaultButton() == box.button(tools.QMessageBox.StandardButton.Cancel)
        field = next(answers)
        if field is None:
            return tools.QMessageBox.StandardButton.Cancel
        field.setText("different")
        return tools.QMessageBox.StandardButton.Yes

    monkeypatch.setattr(tools.QMessageBox, "exec", decide)
    for field in (None, window.formal_run_id, window.template_id, window.proof, window.template_output):
        previous = field.text() if field else ""
        window._capture(formal=True)
        if field:
            assert field.text() == "different"
            field.setText(previous)
    assert not calls and not (tmp_path / "new.yaml").exists()
    assert not state["reloads"]


def test_formal_sender_rejects_shared_and_relative_names_before_lookup(monkeypatch):
    from pathlib import Path

    from omnicrawler.services.task_tools import formal_destination

    with monkeypatch.context() as guard:
        guard.setattr(Path, "resolve", lambda *_a, **_k: pytest.fail("unexpected lookup"))
        for name in ("relative.yaml", "//example.invalid/share/task.yaml", r"\\example.invalid\share\task.yaml"):
            with pytest.raises(ValueError):
                formal_destination(name)
