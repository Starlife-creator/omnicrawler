from __future__ import annotations

import csv
import json
import time
from datetime import datetime, timedelta

import pytest


@pytest.fixture(scope="module")
def qt_app():
    widgets = pytest.importorskip("PySide6.QtWidgets")
    # 测试隔离：前序单测可能改动 i18n 全局语言（如切英文），GUI 断言依赖中文
    # 文案，故在此重置为默认 zh_CN，避免跨文件状态泄漏导致 flaky。
    from omnicrawler.gui import i18n

    i18n.set_language("zh_CN")
    return widgets.QApplication.instance() or widgets.QApplication([])


def test_result_table_stream_filter_evidence_paging_and_exports(qt_app, tmp_path, monkeypatch):
    from PySide6.QtCore import QModelIndex
    from PySide6.QtGui import QDesktopServices
    from PySide6.QtWidgets import QFileDialog, QMessageBox, QProgressDialog

    from omnicrawler.gui.views.result_table import CsvStreamModel, ExportThread, ResultTable

    csv_path = tmp_path / "records.csv"
    with csv_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["record_id", "title", "value"])
        for index in range(1105):
            writer.writerow([f"r{index}", f"title {index}", index])
    (tmp_path / "records.jsonl").write_text(
        '{bad json}\n' + json.dumps({"record_id": "r0", "evidence": {"selector": "h1"}}) + "\n",
        encoding="utf-8",
    )
    model = CsvStreamModel()
    assert model.load_file(tmp_path / "missing.csv") is False
    assert model.load_file(csv_path) is True
    assert model.total_rows == 1105 and model.total_pages == 2
    assert model.rowCount() == 1000 and model.columnCount() == 3
    assert model.data(QModelIndex()) is None
    assert model.data(model.index(0, 1)) == "title 0"
    assert model.headerData(0, __import__("PySide6.QtCore", fromlist=["Qt"]).Qt.Orientation.Horizontal) == "record_id"
    assert model.canFetchMore(QModelIndex()) is False
    model.go_to_page(999)
    model.go_to_page(1)
    assert model.rowCount() == 105

    view = ResultTable()
    assert view.load_csv(tmp_path / "missing.csv") is False
    assert view.load_csv(csv_path) is True

    # 等待异步 CSV 索引完成（模型有行数据后才能触发 _show_evidence）
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        qt_app.processEvents()
        if view._model.rowCount() > 0:
            break
        time.sleep(0.02)
    assert view._model.rowCount() > 0, "CSV 索引超时"

    view._apply_filter("title 10")
    view._apply_filter("")
    view._show_evidence(view._proxy.index(0, 0), QModelIndex())
    # 等待异步证据加载完成
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        qt_app.processEvents()
        if "selector" in view._evidence.toPlainText():
            break
        time.sleep(0.02)
    assert "selector" in view._evidence.toPlainText()
    view._current_page = 1
    view._go_first()
    view._go_next()
    view._go_prev()
    view._go_last()
    view._go_to_page(1)
    view.refresh()

    # 等待 refresh() 触发的异步 CSV 索引完成
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        qt_app.processEvents()
        if view._model.rowCount() > 0:
            break
        time.sleep(0.02)

    messages = []
    monkeypatch.setattr(QMessageBox, "information", lambda *args: messages.append(args[2]) or QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QMessageBox, "critical", lambda *args: messages.append(args[2]) or QMessageBox.StandardButton.Ok)
    filtered = tmp_path / "filtered.csv"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args, **kwargs: (str(filtered), "CSV"))
    view._export_filtered_csv()
    assert filtered.is_file()
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda *args: True)
    view._open_folder()
    progress = QProgressDialog()
    view._on_export_finished(True, "ok.xlsx", progress)
    view._on_export_finished(False, "error", progress)

    output = tmp_path / "records.xlsx"
    result = []
    worker = ExportThread(csv_path, output)
    worker.finished_signal.connect(lambda ok, message: result.append((ok, message)))
    worker.run()
    assert result[-1][0] is True and output.is_file()


def test_yaml_editor_sync_diff_format_and_file_paths(qt_app, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    from omnicrawler.gui.core.config_model import CrawlConfig
    from omnicrawler.gui.views.yaml_editor import YamlEditor

    config = CrawlConfig(project_name="visual_task", seed_urls=["https://example.com"], max_pages=5)
    editor = YamlEditor()
    monkeypatch.setattr(QMessageBox, "critical", lambda *args: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: QMessageBox.StandardButton.Ok)
    statuses = []
    editor.sync_status.connect(statuses.append)
    editor.set_config(config)
    assert editor.get_config().project_name == "visual_task"
    editor._try_sync_from_editor()
    assert "已同步" in statuses
    editor.set_yaml_text("not: [valid")
    assert editor.get_config() is None
    editor._try_sync_from_editor()
    assert any("解析错误" in status for status in statuses)
    editor.set_config(config)
    # ★ 2026-12-03：`concurrency` 必须与上面那个 `CrawlConfig` **不同**才会产生 diff。
    #   之前写的 `concurrency=4` 之所以能产生 diff，是因为 GUI 张量默认当时是 **2**
    #   而 CLI 默认是 4 —— 那个不一致本身已被修正为单点真源，
    #   于是这里两个对象的 concurrency 相等、diff 消失。用一个**确实不同**的值。
    other = CrawlConfig(
        project_name="other", seed_urls=["https://example.com/2"],
        max_pages=9, concurrency=CrawlConfig().concurrency + 2,
    )
    diffs = editor._compute_diffs(config, other)
    assert {item[0] for item in diffs} >= {"项目名", "种子 URL", "最大页数", "并发数"}
    editor._apply_choices({item[0]: "form" for item in diffs})
    editor._apply_choices({item[0]: "editor" for item in diffs})
    editor._format_yaml()
    path = tmp_path / "task.yaml"
    path.write_text(editor._editor.toPlainText(), encoding="utf-8")
    assert editor.load_file(path)
    assert not editor.load_file(tmp_path / "missing.yaml")
    monkeypatch.setattr(QMessageBox, "question", lambda *args, **kwargs: QMessageBox.StandardButton.Yes)
    path.write_text(path.read_text(encoding="utf-8") + "\n# changed", encoding="utf-8")
    editor._check_external_change()


def test_yaml_editor_sync_validates_all_sections(qt_app, monkeypatch):
    """2026-09-24：同步校验必须覆盖全部段（不再只手工重造 project/source 两段）。

    反向护栏：编辑器里未知顶层 key / 缺必需段 ⇒ 同步必须判红（此前这类错误
    完全不进校验，属「验收条件未闭环」型缺陷——测试与 lint 都不报）。
    """
    from PySide6.QtWidgets import QMessageBox

    from omnicrawler.gui.core.config_model import CrawlConfig
    from omnicrawler.gui.views.yaml_editor import YamlEditor

    config = CrawlConfig(project_name="full_task", seed_urls=["https://example.com"], max_pages=5)
    editor = YamlEditor()
    monkeypatch.setattr(QMessageBox, "critical", lambda *args: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: QMessageBox.StandardButton.Ok)
    statuses = []
    editor.sync_status.connect(statuses.append)

    # 正例 1：表单生成的完整 YAML（含 crawl/http/extract 等全部必需段）→ 同步成功
    editor.set_config(config)
    statuses.clear()
    editor._try_sync_from_editor()
    assert "已同步" in statuses

    # 正例 2：附加一个合法的可选段（ALLOWED_TOP_KEYS 内、表单不生成）→ 仍同步成功
    editor._editor.setPlainText(editor._editor.toPlainText() + "\nbrowser:\n  headless: true\n")
    statuses.clear()
    editor._try_sync_from_editor()
    assert "已同步" in statuses

    # 反例 1：未知顶层 key ⇒ 必须红（修复前这类错误静默通过）
    editor._editor.setPlainText(editor._editor.toPlainText() + "\nrogue_section:\n  evil: true\n")
    statuses.clear()
    editor._try_sync_from_editor()
    assert any("未知的顶层配置项" in s for s in statuses), statuses

    # 反例 2：缺必需段（只留 project/source）⇒ 必须红
    editor._editor.setPlainText(
        "project:\n  name: partial\nsource:\n  kind: static_html\n"
        "  seeds:\n  - https://example.com\n"
    )
    statuses.clear()
    editor._try_sync_from_editor()
    assert any("YAML 校验失败" in s for s in statuses), statuses


def test_log_console_filters_search_redaction_trim_and_export(qt_app, tmp_path, monkeypatch):
    from PySide6.QtGui import QTextCursor
    from PySide6.QtWidgets import QFileDialog

    import omnicrawler.gui.widgets.log_console as module
    from omnicrawler.gui.widgets.log_console import LogConsole

    console = LogConsole()
    console.append_log("GET https://secret.example/path?token=abc selector='.private'", "info")
    console.append_log("warning message", "warn")
    console.append_log("error exception", "error")
    console._set_filter("warn")
    assert "warning" in console._editor.toPlainText()
    console._set_filter("all")
    cursor = console._editor.textCursor()
    cursor.movePosition(QTextCursor.MoveOperation.Start)
    cursor.movePosition(QTextCursor.MoveOperation.Right, QTextCursor.MoveMode.KeepAnchor, 5)
    console._editor.setTextCursor(cursor)
    console._copy_selected()
    console._search_highlight()
    redacted = console._redact_log("https://private.example/a?q=1 selector=#secret xpath=//hidden")
    assert "private.example" not in redacted and "REDACTED" in redacted
    output = tmp_path / "logs.txt"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args, **kwargs: (str(output), "txt"))
    console.export_logs()
    assert output.is_file() and "secret.example" not in output.read_text(encoding="utf-8")
    monkeypatch.setattr(module, "MAX_BLOCKS", 2)
    monkeypatch.setattr(module, "TRIM_HEAD", 1)
    console.append_log("trim me", "info")
    console._do_trim()
    console.clear()
    assert console._all_logs == []


def test_task_history_persistence_cleanup_and_signals(qt_app, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    from omnicrawler.gui.views.task_history import TaskHistory

    config = tmp_path / "task.yaml"
    config.write_text("source: {}", encoding="utf-8")
    history = TaskHistory(tmp_path)
    history.load_history()
    history.add_record("id", "project", str(config), str(tmp_path / "work"))
    history.update_record("id", "finished")
    assert history._list.count() == 1
    loaded, viewed = [], []
    history.load_config_requested.connect(loaded.append)
    history.view_results_requested.connect(lambda workspace, run_id: viewed.append((workspace, run_id)))
    history._list.setCurrentRow(0)
    history._load_selected()
    history._view_results()
    assert loaded == [str(config)] and viewed == [(str(tmp_path / "work"), "")]
    old = dict(history._records[0])
    old["task_id"] = "old"
    old["started_at"] = (datetime.now() - timedelta(days=90)).isoformat()
    invalid = dict(old, task_id="invalid", started_at="not-a-date")
    history._records.extend([old, invalid])
    # A3：清理前有确认门——测试中直接确认通过
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)
    history._cleanup()
    assert all(record["task_id"] != "old" for record in history._records)
    monkeypatch.setattr(QMessageBox, "information", lambda *args: QMessageBox.StandardButton.Ok)
    config.unlink()
    history._list.setCurrentRow(0)
    history._load_selected()


def test_desktop_validator_covers_schema_and_selector_errors():
    from omnicrawler.gui.core.config_model import CrawlConfig, FieldDef
    from omnicrawler.gui.core.validator import validate_full_config, validate_schema, validate_selector_format

    # ★ 2026-12-11：jsonpath 那条从裸 key `item.title` 换成引号键 `$['item']`。
    #   裸 key 现在与引擎一致地**放行**（见 `test_jsonpath_bare_key_is_accepted`），
    #   本用例的目的是「校验器能对各类错误各报一条」，不是断言裸 key 非法 ——
    #   换成一个仍然非法、且同样属于 JSONPath 的写法，覆盖面不缩水。
    cases = (
        FieldDef("css_json", "$.item", "css"), FieldDef("css_xpath", "//h1", "css"),
        FieldDef("xpath_json", "$.item", "xpath"), FieldDef("xpath_css", ".title", "xpath"),
        FieldDef("json", "$['item']", "jsonpath"), FieldDef("empty", "", "css"),
    )
    assert all(validate_selector_format(field) for field in cases)
    # 裸 key 与引擎同口径放行（此前被误拒）。
    assert validate_selector_format(FieldDef("json_bare", "item.title", "jsonpath")) == []
    errors, warnings = validate_schema({"unknown": 1, "project": [], "source": [], "extract": [], "crawl": {}, "http": {}})
    assert errors and warnings
    errors, warnings = validate_schema({"project": {}, "source": {"kind": "bad", "seeds": "x"}, "extract": {"fields": {}}, "crawl": {}, "http": {}})
    assert errors and warnings
    config = CrawlConfig(seed_urls=["https://example.com/{{id}}"], source_kind="unsupported", fields=list(cases))
    errors, warnings = validate_full_config(config)
    assert errors and warnings


def test_api_pagination_invalid_limit_falls_back_safely():
    from omnicrawler.extraction.api_discovery import ApiEndpointProfile, _pagination_config

    profile = ApiEndpointProfile(
        "https://example.com/api", "https://example.com/api?offset=0&limit=bad", "GET", 200,
        "application/json", "items", 1,
        {"offset": {"location": "query", "sample": 0}, "limit": {"location": "query", "sample": "bad"}},
        {}, {}, .8, {},
    )
    assert _pagination_config(profile)["step"] == 1
