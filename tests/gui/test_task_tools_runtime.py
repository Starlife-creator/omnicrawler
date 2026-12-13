"""Task diagnostics continue using the dialog's owned-worker and stale-result guards."""
import hashlib
import json
import os
import threading
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPushButton, QWidget

from omnicrawler.gui.views.task_tools import TaskToolsDialog
from omnicrawler.services import repair_workflow
from omnicrawler.services.task_tools import TaskAction, execute


def test_runtime_display_and_stale_result_guard(tmp_path):
    app = QApplication.instance() or QApplication([])
    path = tmp_path / "task.yaml"
    path.write_text("project: {name: example}\nsource: {kind: static_html, seeds: [https://example.org]}\n", encoding="utf-8")
    parent = QWidget()
    current = [path]
    dialog = TaskToolsDialog(path, lambda: current[0], lambda: "task", lambda: None, parent)
    report = {"stages": [{"title": "Fetch", "detail": "configured", "check": "retry", "runtime_status": "failed", "runtime_detail": {"error_types": {"ValueError": 1}}}],
              "runtime": {"run_id": "original", "status": "partial_success", "config_match": "matching"}}
    dialog._done("workflow", {}, report)
    assert "存在失败" in dialog.workflow_steps.item(0).text()
    assert "ValueError" in dialog.workflow_details.toPlainText()
    current[0] = tmp_path / "other.yaml"
    dialog._done("workflow", {}, {**report, "runtime": {"run_id": "late"}})
    assert dialog.run_id.text() == "original"
    dialog._close_pending = True
    dialog._done("workflow", {}, report)
    assert dialog._worker is None
    dialog.close()
    parent.close()
    app.processEvents()


def test_suppressed_notice_explains_reason_and_cannot_be_retried(tmp_path):
    from PySide6.QtCore import Qt

    app = QApplication.instance() or QApplication([])
    path = tmp_path / "task.yaml"
    path.write_text("project: {name: example}\nsource: {kind: static_html, seeds: [https://example.org]}\n", encoding="utf-8")
    parent = QWidget()
    dialog = TaskToolsDialog(path, lambda: path, lambda: "task", lambda: None, parent)
    dialog._done("notifications:report", {}, {"enabled": True, "deliveries": [{
        "event_id": "suppressed", "status": "suppressed", "attempts": 0,
        "suppression_reason": "relative_baseline_zero",
    }]})
    item = dialog.notifications.item(0)
    assert "已抑制" in item.text()
    assert "原值为零" in item.toolTip()
    assert not item.flags() & Qt.ItemFlag.ItemIsEnabled
    dialog.close()
    parent.close()
    app.processEvents()


def test_discovery_view_separates_saved_and_current_counts_without_guessing_zero(tmp_path):
    app = QApplication.instance() or QApplication([])
    path = tmp_path / "task.yaml"
    path.write_text("project: {name: example}\nsource: {kind: static_html, seeds: [https://example.org]}\n", encoding="utf-8")
    parent = QWidget()
    dialog = TaskToolsDialog(path, lambda: path, lambda: "task", lambda: None, parent)
    try:
        dialog._done("coverage", {}, {"run_id": "previous", "known_discovery_gaps": 2, "workspace_unfinished_requests": 0,
                                      "coverage_at_run_end": {"known_discovery_gaps": 4, "workspace_unfinished_requests": 1}})
        text = dialog.result_view.toPlainText()
        assert "运行结束时：已知遗漏链接 4，未完成请求 1" in text
        assert "当前仍未解决的链接：2" in text and "当前工作区未完成请求：0" in text
        assert "全站覆盖：未知" in text
        dialog._done("coverage", {}, {"status": "not_started", "gap_paths": []})
        text = dialog.result_view.toPlainText()
        assert "运行结束时：已知遗漏链接 未知" in text
        assert "当前仍未解决的链接：未知" in text
    finally:
        dialog.close()
        parent.close()
        app.processEvents()


def test_delivery_correction_and_missing_file_offer_review_only_for_current_task(tmp_path):
    app = QApplication.instance() or QApplication([])
    path = tmp_path / "task.yaml"
    path.write_text("project: {name: example}\n", encoding="utf-8")
    parent = QWidget()
    current = [path]
    dialog = TaskToolsDialog(path, lambda: current[0], lambda: "task", lambda: None, parent)
    try:
        step = {"step": "delivery", "state": "repair_delivery", "action": "JSONL 交付可能受更正影响，请先核对。"}
        report = {"steps": [step], "next_step": step, "output_directory": "old-output"}
        dialog._done("onboarding", {}, report)
        text = dialog.result_view.toPlainText()
        assert "JSONL" in text and "更正" in text and "待核对交付" in text and dialog._worker is None
        assert not dialog.open_report.isEnabled()
        current[0] = tmp_path / "another.yaml"
        dialog._done("onboarding", {}, report)
        text = dialog.result_view.toPlainText()
        assert "当前任务已变化" in text and "old-output" not in text
        current[0] = path
        dialog._close_pending = True
        dialog._done("onboarding", {}, report)
        assert dialog.result_view.toPlainText() == text
    finally:
        dialog.close()
        parent.close()
        app.processEvents()


@pytest.fixture
def replay_dialog(qapp, tmp_path, monkeypatch, request):
    from omnicrawler.gui.i18n import set_language

    set_language(getattr(request, "param", "zh_CN"))
    task = tmp_path / "saved.yaml"
    task.write_text(
        "project: {name: multi, workspace: work}\nsource: {kind: static_html, seeds: [https://example.test/]}\n"
        'extract: {item_selector: .card, fields: {title: {selector: .old}, price: {xpath: ".//span[@data-old]"}}}\n'
        "ai: {mode: local, privacy: {allow_page_text: true}}\n", encoding="utf-8",
    )

    def sample(name, title_classes, prior):
        return {"sample_id": name, "url": "https://example.test/" + name,
                "html": f'<!--{name}--><div class="card"><b class="{title_classes}">Private title</b>'
                        f'<span {prior} data-new="1">Private price</span></div>',
                "expected": [{"title": "Private title", "price": "Private price"}]}

    evidence = tmp_path / "labels.json"
    evidence.write_text(json.dumps({
        "format": 1, "training": sample("train", "new", ""),
        "current": [sample("current", "old new", "")],
        "historical": [sample("history", "old new", 'data-old="1"')],
    }), encoding="utf-8")
    answers = iter(['{"rule_type":"css","selector":".new"}',
                    '{"rule_type":"xpath","selector":".//span[@data-new]"}'])
    provider = SimpleNamespace(check_content_allowed=lambda *_: None,
                               generate=lambda _: SimpleNamespace(text=next(answers)))
    monkeypatch.setattr(repair_workflow, "build_provider", lambda *a, **kw: provider)
    report = repair_workflow.execute("preview", config_path=task, evidence=evidence, generate=True, max_rounds=2)
    assert [entry["comparison"]["improves_safely"] for entry in report["candidates"]] == [False, True]

    def forbidden(*_a, **_kw):
        pytest.fail("Replay must not generate, confirm, reload, use the network or write repair state")

    for name in ("build_provider", "session_lease", "_publish", "ObservationStore", "atomic_write"):
        monkeypatch.setattr(repair_workflow, name, forbidden)
    monkeypatch.setattr("socket.socket.connect", forbidden)
    parent = QWidget()
    dialog = TaskToolsDialog(task, lambda: task, lambda: "saved", forbidden, parent)
    monkeypatch.setattr(dialog, "_confirm", forbidden)
    try:
        dialog.evidence.setText(str(evidence))
        dialog.candidate.setText(str(tmp_path / "unrelated-missing-candidate.json"))
        dialog.replay_preview.setText(report["report"])
        dialog.show()
        yield dialog, report
    finally:
        if dialog._worker is not None:
            dialog._worker.requestInterruption()
            assert dialog._worker.wait(5000)
            qapp.processEvents()
        dialog.close()
        parent.close()
        qapp.processEvents()


@pytest.mark.parametrize("index", [0, 1])
def test_replay_button_uses_only_selected_rule_without_applying(replay_dialog, index, qapp, tmp_path):
    dialog, report = replay_dialog
    selected = report["candidates"][index]["candidate"]
    assert not dialog.replay_candidate_id.text()
    dialog.replay_candidate_id.setText(selected["candidate_id"])
    dialog._preview_binding = "another local preview"
    before = {f: f.read_bytes() for f in tmp_path.rglob("*") if f.is_file()}
    tab, = [i for i in range(dialog.tabs.count()) if dialog.tabs.tabText(i) == "规则修复"]
    dialog.tabs.setCurrentIndex(tab)
    qapp.processEvents()
    button, = [b for b in dialog.findChildren(QPushButton) if b.accessibleName() == "只读复跑所选规则"]
    assert button.isVisible() and not button.visibleRegion().isEmpty()
    if index:
        QTest.keyClick(button, Qt.Key.Key_Space)
    else:
        button.click()
    worker = dialog._worker
    assert worker is not None and worker.wait(5000)
    qapp.processEvents()
    assert dialog._worker is None and dialog.tabs.isEnabled()
    text = dialog.result_view.toPlainText()
    assert selected["candidate_id"] in text and selected["new_rule"] in text
    assert "未调用 AI" in text and "未应用" in text
    assert ("改善且兼容历史：是" if index else "改善且兼容历史：否") in text
    assert "Private" not in text and "example.test" not in text
    assert not dialog._preview_binding and not dialog.open_report.isEnabled()
    assert {f: f.read_bytes() for f in tmp_path.rglob("*") if f.is_file()} == before
    dialog.replay_candidate_id.clear()
    assert selected["candidate_id"] not in dialog.result_view.toPlainText()


@pytest.mark.parametrize("replay_dialog", ["en_US"], indirect=True)
def test_replay_english_dialog_uses_compiled_catalog(replay_dialog, qapp):
    dialog, report = replay_dialog
    assert dialog.windowTitle() == "Templates, delivery analysis and recovery"
    tab, = [i for i in range(dialog.tabs.count()) if dialog.tabs.tabText(i) == "Rule repair"]
    dialog.tabs.setCurrentIndex(tab)
    qapp.processEvents()
    assert dialog.evidence.accessibleName() == "Snapshot evidence"
    assert dialog.candidate.accessibleName() == "Local candidate rule"
    assert dialog.replay_preview.accessibleName() == "Original AI preview file"
    assert dialog.replay_candidate_id.accessibleName() == "Candidate ID from the original preview"
    assert dialog.replay_candidate_id.placeholderText() == "Copy candidate_id from the preview"
    button, = [b for b in dialog.findChildren(QPushButton) if b.text() == "Replay selected rule (read-only)"]
    assert button.accessibleName() == button.text() and not button.visibleRegion().isEmpty()
    button.click()
    assert dialog._worker is None and "enter a candidate ID" in dialog.result_view.toPlainText()
    for entry, answer in zip(report["candidates"], ("No", "Yes"), strict=True):
        rule = entry["candidate"]
        dialog.replay_candidate_id.setText(rule["candidate_id"])
        QTest.keyClick(button, Qt.Key.Key_Space)
        worker = dialog._worker
        assert worker is not None and worker.wait(5000)
        qapp.processEvents()
        assert dialog.result_view.toPlainText().splitlines() == [
            "Preview reproduced. No AI call was made and no rule was applied.",
            f"Candidate ID: {rule['candidate_id']}",
            f"Field: {rule['field']} ({rule['rule_type']})",
            f"Original rule: {rule['old_rule']}",
            f"Candidate rule: {rule['new_rule']}",
            f"Improves results and matches historical samples: {answer}",
        ]
        assert not dialog._preview_binding and not dialog.open_report.isEnabled()
        dialog.replay_candidate_id.clear()
        assert "Replay inputs changed" in dialog.result_view.toPlainText()


@pytest.mark.parametrize("changed", ["config", "evidence", "preview", "id", "task", "draft", "closed"])
def test_replay_drops_stale_worker_result(replay_dialog, changed):
    from pathlib import Path

    dialog, report = replay_dialog
    cid = report["candidates"][1]["candidate"]["candidate_id"]
    dialog.replay_candidate_id.setText(cid)
    args = dialog._replay_arguments()
    task = dialog.config_path
    action = TaskAction("repair:replay", task, hashlib.sha256(task.read_bytes()).hexdigest(), args)
    result = execute(action)
    assert result["candidate_id"] == cid and result["comparison"] == report["candidates"][1]["comparison"]
    if changed in {"config", "evidence", "preview"}:
        path = {"config": task, "evidence": Path(args["evidence"]), "preview": Path(args["preview_path"])}[changed]
        path.write_bytes(path.read_bytes() + b"\n")
        with pytest.raises(ValueError):
            execute(action)
    elif changed == "id":
        dialog.replay_candidate_id.setText(report["candidates"][0]["candidate"]["candidate_id"])
    elif changed == "task":
        dialog._current_path = lambda: task.with_name("another.yaml")
    elif changed == "draft":
        dialog._current_token = lambda: "edited"
    else:
        dialog._close_pending = True
    dialog._done(action.name, args, result)
    assert cid not in dialog.result_view.toPlainText() and not dialog._preview_binding


def test_replay_rejects_missing_or_nonlocal_inputs_and_unrelated_options(replay_dialog, monkeypatch):
    dialog, report = replay_dialog
    monkeypatch.setattr(dialog, "_launch", lambda *_: pytest.fail("invalid inputs dispatched"))
    dialog._report_path = "prior-unrelated-report"
    dialog.open_report.setEnabled(True)
    dialog._replay_repair()
    assert not dialog.open_report.isEnabled() and not dialog._report_path
    dialog.replay_candidate_id.setText(report["candidates"][0]["candidate"]["candidate_id"])
    args = dialog._replay_arguments()
    for value in ("", "relative.json", "//example.invalid/share/replay.json", r"\\example.invalid\share\r.json"):
        dialog.replay_preview.setText(value)
        dialog._replay_repair()
    for extra in ({"confirmed": True}, {"generate": True}, {"candidate": "another.json"},
                  {"candidate_id": report["candidates"][1]["candidate"]["candidate_id"]}):
        with pytest.raises(ValueError):
            execute(TaskAction("repair:replay", dialog.config_path, dialog._config_sha, {**args, **extra}))


def test_replay_unknown_id_restores_controls_without_echoing_private_data(replay_dialog, qapp):
    dialog, _report = replay_dialog
    dialog.replay_candidate_id.setText("Private unknown ID")
    dialog._replay_repair()
    worker = dialog._worker
    assert worker is not None and worker.wait(5000)
    qapp.processEvents()
    assert dialog._worker is None and dialog.tabs.isEnabled() and not dialog._preview_binding
    text = dialog.result_view.toPlainText()
    assert "无法复现原预览" in text and "Private" not in text


def test_close_during_replay_suppresses_late_result(replay_dialog, monkeypatch, qapp):
    from omnicrawler.gui.views import task_tools

    dialog, report = replay_dialog
    cid = report["candidates"][1]["candidate"]["candidate_id"]
    dialog.replay_candidate_id.setText(cid)
    started, release = threading.Event(), threading.Event()

    def wait_after_replay(action):
        result = execute(action)
        started.set()
        assert release.wait(5)
        return result

    monkeypatch.setattr(task_tools, "execute", wait_after_replay)
    dialog._replay_repair()
    worker = dialog._worker
    try:
        assert worker is not None and started.wait(5)
        dialog.reject()
        dialog.reject()
        assert worker.isInterruptionRequested() and dialog.isVisible()
    finally:
        release.set()
        assert worker is not None and worker.wait(5000)
        qapp.processEvents()
    assert dialog._worker is None and not dialog.isVisible()
    assert cid not in dialog.result_view.toPlainText() and not dialog._preview_binding


@pytest.mark.parametrize("valid", [True, False])
def test_replay_finished_before_close_cannot_publish_a_queued_result(replay_dialog, qapp, valid):
    dialog, report = replay_dialog
    cid = report["candidates"][1]["candidate"]["candidate_id"]
    dialog.replay_candidate_id.setText(cid if valid else "unknown")
    dialog._replay_repair()
    worker = dialog._worker
    assert worker is not None and worker.wait(5000)
    # The worker has finished, but its queued success/failure has not reached the UI.
    dialog.reject()
    assert not dialog.isVisible()
    before = dialog.result_view.toPlainText()
    qapp.processEvents()
    assert dialog._worker is None and dialog.result_view.toPlainText() == before
