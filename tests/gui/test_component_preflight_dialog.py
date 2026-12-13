"""Real preflight and modal decisions; no component install, network, or crawler."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

pytest.importorskip("PySide6")
from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QApplication,
    QLabel,
    QListWidget,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QWidget,
)

from omnicrawler.core.config import load_config
from omnicrawler.gui.core.config_serializer import load_yaml_versioned
from omnicrawler.gui.delegates.config_manager import ConfigManager
from omnicrawler.gui.delegates.run_controller import RunController
from omnicrawler.gui.navigation import NavKey
from omnicrawler.gui.views import dependency_dialog
from omnicrawler.gui.views.market import MarketView
from omnicrawler.pipeline_ops.preflight import run_preflight


@pytest.fixture
def desktop(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    window = QWidget()
    window._project_root = tmp_path
    window._config_path = tmp_path / "task.yaml"
    window._omnicrawler_available = True
    window._log_console = SimpleNamespace(append_log=lambda *_: None, clear=lambda: None)
    window._task_canvas = SimpleNamespace(trial_matches_fields=lambda: True)
    window._config_delegate = ConfigManager(window)
    window._run_delegate = RunController(window)
    window._nav = QListWidget(window)
    window._nav.addItems(["Task", "Market"])
    window._nav_row_by_key = {NavKey.PLUGIN_MARKET: 1}
    window._nav.setCurrentRow(0)
    window._resource_monitor = SimpleNamespace(set_pid=lambda *_: None)
    window._set_status = lambda *_: None
    window._progress_bar = QProgressBar(window)
    for name in ("_run_btn", "_pause_btn", "_stop_btn"):
        setattr(window, name, QPushButton(window))
    window._progress_url_label, window._elapsed_label = QLabel(window), QLabel(window)
    actions, prompts, starts = [], [], []
    window._task_runner = SimpleNamespace(is_running=False, state="idle", start=lambda cfg: starts.append(cfg))
    window.show()
    app.processEvents()

    def unexpected(*args, **kwargs):
        actions.append("unexpected install or request")
        pytest.fail("No dependency install, mirror, or remote access is expected")

    monkeypatch.setattr(dependency_dialog, "install_with_mirror_offer", unexpected)
    monkeypatch.setattr("socket.socket.connect", unexpected)
    original = QMessageBox.exec

    def run(case, decision="cancel", during=None):
        plugin = tmp_path / "plugins_installed" / "demo"
        plugin.mkdir(parents=True, exist_ok=True)
        (plugin / "plugin.yaml").write_text("name: demo\nversion: 1.0.0\n"
            "requires_components: [ocr.paddle, text.ocr-language-chi-sim]\n", encoding="utf-8")
        task = {"project": {"name": "fixture", "root": ".", "workspace": "work"},
                "source": {"kind": "static_html", "seeds": ["https://example.invalid/"]},
                "extract": {"fields": {"title": {"selector": "h2"}}}}
        if case in {"optional", "mixed"}:
            task["plugins"] = {"enabled_market_plugins": ["demo"]}
        if case in {"required", "mixed", "text"}:
            task["processors"] = {"pdf": {"enabled": True, "ocr_backend": "paddle",
                "ocr_component": "absent-local-ocr", "skip_ocr": case == "text"}}
        window._config_path.write_text(json.dumps(task), encoding="utf-8")
        model, version = load_yaml_versioned(window._config_path)
        window._config_delegate.activate_document(model, window._config_path, disk_sha256=version)
        snapshot = window._config_path.read_bytes()
        report = run_preflight(load_config(window._config_path))

        def modal(box):
            buttons = {b.objectName(): b for b in box.buttons()}
            prompts.append((box.text(), box.informativeText(), box.detailedText(), box.textFormat(),
                            set(buttons), box.defaultButton().objectName() if box.defaultButton() else None))

            def answer():
                if during is not None:
                    during(window)
                target = buttons.get(decision)
                if target is None:
                    box.close()
                else:
                    target.click()

            QTimer.singleShot(0, answer)
            return original(box)

        monkeypatch.setattr(QMessageBox, "exec", modal)
        window._run_delegate.run_task()
        app.processEvents()
        assert not actions
        if during is None:
            assert window._config_path.read_bytes() == snapshot
        return report

    yield window, run, prompts, starts
    if timer := getattr(window, "_task_elapsed_timer", None):
        timer.stop()
    window.close()
    window.deleteLater()
    app.processEvents()


@pytest.mark.parametrize("case", ["required", "mixed"])
def test_required_ocr_never_falls_through_to_run_or_python_installer(desktop, case):
    _, run, prompts, starts = desktop
    report = run(case, "continueTask")
    assert not report["ok"]
    assert any(c["code"] == "ocr_component" and c["status"] == "error" for c in report["checks"])
    assert not starts
    assert len(prompts) == 1
    title, info, detail, fmt, buttons, default = prompts[0]
    assert "absent-local-ocr" in title + info + detail
    assert fmt == Qt.TextFormat.PlainText and default == "cancelTask"
    assert "continueTask" not in buttons and "reviewComponents" in buttons
    assert ("ocr.paddle" in detail) == (case == "mixed")


@pytest.mark.parametrize(("decision", "runs"), [("continueTask", 1), ("cancelTask", 0), ("close", 0)])
def test_only_an_explicit_warning_choice_can_continue(desktop, decision, runs):
    _, run, prompts, starts = desktop
    report = run("optional", decision)
    assert report["ok"] and len(starts) == runs
    checks = [c for c in report["checks"] if (c["fix"] or {}).get("action") == "install_component"]
    assert len(checks) == 1
    assert len(prompts) == 1
    title, info, detail, fmt, buttons, default = prompts[0]
    assert fmt == Qt.TextFormat.PlainText and default == "cancelTask"
    assert {"reviewComponents", "continueTask"} <= buttons
    assert "demo" in title + info and "ocr.paddle" in title + info
    assert "text.ocr-language-chi-sim" in detail and checks[0]["message"] in detail


@pytest.mark.parametrize("case", ["required", "optional"])
def test_review_selects_actual_component_pane_without_scheduling_a_start(desktop, tmp_path, case):
    window, run, prompts, starts = desktop
    # Keep the actual pane hidden: selection is real, showEvent must not query remote catalogs here.
    market = window._plugin_market = MarketView(project_root=tmp_path)
    market._tabs.setCurrentIndex(market._tabs.count() - 1)
    try:
        run(case, "reviewComponents")
        assert len(prompts) == 1 and not starts
        assert window._nav.currentRow() == 1
        assert market._tabs.currentIndex() == 0
        assert market._market_tabs.currentWidget() is market._component_manager
        assert not market._component_manager._loaded_once
        market.installation_completed.emit("demo")
        QApplication.processEvents()
        assert not starts
    finally:
        market.close()
        market.deleteLater()


@pytest.mark.parametrize("case", ["plain", "text"])
def test_unused_or_explicitly_skipped_ocr_needs_no_prompt(desktop, case):
    _, run, prompts, starts = desktop
    report = run(case)
    assert report["ok"] and len(starts) == 1
    assert not prompts


@pytest.mark.parametrize("change", ["closed", "model", "file", "switch", "pending", "running"])
@pytest.mark.parametrize("decision", ["continueTask", "reviewComponents"])
def test_modal_decision_dies_with_the_task(desktop, change, decision):
    window, run, prompts, starts = desktop

    def stale(owner):
        if change == "closed":
            owner.hide()
        elif change == "model":
            owner._config.project_name = "changed"
        elif change == "pending":
            owner._yaml_editor = SimpleNamespace(has_pending_edit=lambda: True)
        elif change == "running":
            owner._task_runner.is_running = True
        elif change == "file":
            owner._config_path.write_text("{}", encoding="utf-8")
        else:
            owner._config_path = owner._config_path.with_name("different.yaml")

    run("optional", decision, stale)
    assert len(prompts) == 1 and not starts and window._nav.currentRow() == 0


def test_failed_review_never_falls_back_to_running_the_task(desktop, monkeypatch):
    _, run, prompts, starts = desktop

    def failed(*_):
        raise RuntimeError("component dialog unavailable")

    monkeypatch.setattr(dependency_dialog, "review_components", failed)
    run("required")
    assert not starts and not prompts


def test_failed_navigation_does_not_continue_after_choosing_the_market(desktop, monkeypatch):
    window, run, prompts, starts = desktop
    window._plugin_market = SimpleNamespace(show_components=lambda: pytest.fail("missing route"))
    window._nav_row_by_key = {}
    messages = []
    monkeypatch.setattr("omnicrawler.gui.delegates.run_controller.ToastManager.instance",
                        lambda: SimpleNamespace(warning=messages.append))
    run("optional", "reviewComponents")
    assert messages and prompts and not starts


def test_component_and_python_channels_are_disjoint():
    report = {"checks": [
        {"status": "error", "code": "ocr_component", "fix": None},
        {"status": "warning", "code": "plugin_component_demo", "fix": {
            "action": "install_component", "plugin_id": "demo", "missing_capabilities": ["ocr.paddle"]}},
        {"status": "error", "code": "dependency_native", "fix": {
            "action": "install", "dependency_class": "native", "requirement": "library"}},
        {"status": "ok", "code": "ocr_component", "fix": None},
    ]}
    assert dependency_dialog.component_checks(report) == report["checks"][:2]
    item, = dependency_dialog.dependency_install_items(report)
    assert item["requirement"] == "library" and item["blocking"] is True


@pytest.mark.parametrize("decision", ["continueTask", "reviewComponents"])
def test_changed_file_during_preflight_never_receives_a_decision(desktop, monkeypatch, decision):
    window, run, prompts, starts = desktop

    def changed(config):
        checked = run_preflight(config)
        config.path.write_text("{}", encoding="utf-8")
        return checked

    monkeypatch.setattr("omnicrawler.pipeline_ops.preflight.run_preflight", changed)
    run("optional", decision, lambda _: None)
    assert not prompts and not starts and window._nav.currentRow() == 0


@pytest.mark.parametrize(("case", "expected"), [("required", 0), ("mixed", 0), ("plain", 1), ("text", 1)])
@pytest.mark.parametrize("failure", ["raised", "empty", "missing_check"])
def test_no_report_cannot_clear_an_explicit_ocr_requirement(desktop, monkeypatch, case, expected, failure):
    _, run, prompts, starts = desktop

    def incomplete(_config):
        if failure == "raised":
            raise ValueError("preflight did not complete")
        return {"checks": [] if failure == "empty" else [{"code": "disk_space", "status": "ok"}]}

    monkeypatch.setattr("omnicrawler.pipeline_ops.preflight.run_preflight", incomplete)
    run(case)
    assert not prompts and len(starts) == expected
