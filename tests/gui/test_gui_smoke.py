from __future__ import annotations

import importlib.util
import sys
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.skipif(
    importlib.util.find_spec("PySide6") is None,
    reason="GUI smoke test requires PyQt6",
)


@pytest.fixture(autouse=True)
def _use_chinese_ui_language():
    """Keep GUI text assertions independent from earlier language-switch tests."""

    from omnicrawler.gui import i18n

    i18n.set_language("zh_CN")
    yield
    i18n.set_language("zh_CN")


def _nav_row(window, nav_key: str) -> int:
    """按 **NavKey** 取其在实际导航栏里的行号。

    为什么不用 `NavIndex.X`：那是 NAV_LAYOUT 的**静态行号**，
    而实际导航项会被 visible_entries() 按能力过滤 ——
    未装 document-workbench 时 pdf_workbench / convert_tool
    两行不显示，其后所有项的**运行时行号都前移 2**。

    实测（2026-11-22）：YAML_EDITOR 的静态值是 14，
    而运行时它实际在第 12 行 —— 断言 12 == 14 失败。

    central_area._goto_nav_key 已有同样的教训与解法，这里复用同一判据。
    """
    from omnicrawler.core.capabilities import navigation_capabilities
    from omnicrawler.gui.navigation import visible_entries

    keys = [entry.key for entry in visible_entries(navigation_capabilities())]
    if nav_key not in keys:
        raise AssertionError(
            f"导航项 {nav_key!r} 在当前能力下不可见（可见项：{keys}）"
        )
    return keys.index(nav_key)


def test_task_workspace_template_library_and_rebuild_start_offscreen(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from omnicrawler.gui.main import MainWindow
    from omnicrawler.gui.navigation import NavKey

    # `TemplateLibraryDialog` 已迁到独立模块（gui/views/template_library_dialog.py），
    # `gui.main` 不再导出它 —— 从新位置导入。
    from omnicrawler.gui.template_library_dialog import TemplateLibraryDialog
    from omnicrawler.gui.views.task_canvas import TaskCanvas

    monkeypatch.setattr(MainWindow, "_on_first_launch", lambda self: None)
    app = QApplication.instance() or QApplication([])
    window = MainWindow()
    # P0：旧向导已替换为持续可编辑的任务工作台。
    assert isinstance(window._task_canvas, TaskCanvas)
    for name in ("_intent_section", "_draft_section", "_fields_section",
                 "_trial_section", "_delivery_section"):
        assert hasattr(window._task_canvas, name)
    assert "任务工作台" in window._nav.item(_nav_row(window, NavKey.WORKSPACE)).text()
    assert window._task_canvas._intent_section._title_label.text() == "任务目标"
    assert window._task_canvas._draft_section._title_label.text() == "采集方案"
    assert window._task_canvas._fields_section._title_label.text() == "字段规则"
    assert window._task_canvas._trial_section._title_label.text() == "试跑验证"
    assert window._task_canvas._delivery_section._title_label.text() == "输出与交付"
    assert window._task_canvas.persistent_action_bar().parent() is window._workspace_widget
    assert not window._task_canvas.isAncestorOf(window._task_canvas.persistent_action_bar())

    # 首页入口必须路由到语义一致的工作区，最近任务进入含任务历史的监控页。
    window._home.open_workspace.emit()
    assert window._nav.currentRow() == _nav_row(window, NavKey.WORKSPACE)
    window._home.open_recent.emit()
    assert window._nav.currentRow() == _nav_row(window, NavKey.MONITOR)

    # 简单模式保留完整核心闭环，专业/开发者工具按能力渐进披露。
    window._theme_manager.apply_ui_mode("simple")
    _core_keys = ("home", "workspace", "monitor", "results")
    for index in (_nav_row(window, key) for key in _core_keys):
        assert not window._nav.item(index).isHidden()
    _advanced_keys = ("yaml_editor", "evidence", "plugin_market", "developer")
    for index in (_nav_row(window, key) for key in _advanced_keys):
        assert window._nav.item(index).isHidden()
    window._theme_manager.apply_ui_mode("professional")
    assert not window._nav.item(_nav_row(window, NavKey.YAML_EDITOR)).isHidden()
    assert not window._nav.item(_nav_row(window, NavKey.RESULTS)).isHidden()
    assert window._nav.item(_nav_row(window, NavKey.DEVELOPER)).isHidden()
    window._theme_manager.apply_ui_mode("developer")
    assert all(not window._nav.item(index).isHidden() for index in range(window._nav.count()))

    templates = window._template_loader.discover_templates(force=True)
    # B3：魔法阈值（>=50）在删掉 20 个 legacy 后余量只剩 8，拦不住下一次删除；
    # 改为"必需模板 id 集合"断言（可反向触发：藏掉任一必需模板即红）。
    template_ids = {item.template_id for item in templates}
    _required_templates = {
        "generic/list-detail",
        "generic/single-page",
        "generic/spa-api-discovery",
        "protocols/rest-offset",
        "industries/news-articles",
        "documents/pdf-collection",
    }
    _missing = _required_templates - template_ids
    assert not _missing, f"必需模板缺失：{sorted(_missing)}"
    dialog = TemplateLibraryDialog(templates)
    dialog._search.setText("pdf")
    assert dialog._list.count() >= 1

    window._refresh_canvas()
    assert isinstance(window._task_canvas, TaskCanvas)
    dialog.deleteLater()
    window.deleteLater()
    app.processEvents()


def test_toast_automatically_removes_itself_after_its_duration(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QMainWindow

    from omnicrawler.gui.widgets.toast import ToastOverlay

    app = QApplication.instance() or QApplication([])
    window = QMainWindow()
    window.resize(800, 600)
    window.show()
    overlay = ToastOverlay(window)
    toast = overlay.show_toast("自动消失验证", duration=60)

    assert toast._timer.isActive()
    # The full suite may have queued Qt cleanup from an earlier GUI test.  Poll
    # the event loop instead of assuming a fixed 400ms wall-clock budget.
    for _ in range(80):
        if not overlay._toasts:
            break
        QTest.qWait(25)
        app.processEvents()

    assert overlay._toasts == [], (
        f"timer_active={toast._timer.isActive()} closing={toast._closing} "
        f"close_animation={toast._close_animation is not None}"
    )
    assert overlay.isHidden()
    window.deleteLater()
    app.processEvents()


def test_user_settings_stay_separate_when_switching_tasks(monkeypatch, tmp_path):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import QSettings
    from PySide6.QtWidgets import QApplication

    from omnicrawler.gui import settings
    from omnicrawler.gui.i18n import _
    from omnicrawler.gui.main import MainWindow

    app = QApplication.instance() or QApplication([])
    ini = tmp_path / "settings.ini"
    monkeypatch.setattr(
        settings, "make_qsettings", lambda *_args: QSettings(str(ini), QSettings.Format.IniFormat)
    )
    monkeypatch.setattr(settings.AppSettings, "_instance", None)
    monkeypatch.setattr(MainWindow, "_on_first_launch", lambda self: None)
    profile = settings.AppSettings.instance()
    profile.project_root = str(tmp_path)
    profile.ui_mode = "professional"
    profile.update_feed_url = "https://mirror.example.org/updates"
    window = MainWindow()

    try:
        assert window._config_path is None
        assert window._mode_combo.currentData() == "professional"
        menus = {action.text(): action.menu() for action in window.menuBar().actions()}
        preferences = {action.text() for action in menus[_("设置(&S)")].actions()}
        task_actions = {action.text() for action in menus[_("任务(&T)")].actions()}
        for label in (_("界面语言 / Language"), _("主题"), _("更新源...")):
            assert label in preferences
            assert label not in task_actions
        for label in (_("定时任务..."), _("运行前检查与小样本试跑..."), _("插件管理与权限...")):
            assert label in task_actions
            assert label not in preferences

        for resource_profile in ("economy", "performance"):
            task = tmp_path / f"{resource_profile}.yaml"
            task.write_text(
                f"project: {{name: {resource_profile}}}\n"
                f"resources: {{profile: {resource_profile}}}\n"
                "source: {kind: static_html, seeds: [https://example.org/]}\n",
                encoding="utf-8",
            )
            window._config_delegate._open_recent(str(task))
            assert window._config_path == task
            assert window._resource_profile_combo.currentData() == resource_profile
            assert window._mode_combo.currentData() == "professional"
            assert window._settings.update_feed_url == "https://mirror.example.org/updates"

        task_content = task.read_bytes()
        window._theme_manager.apply_ui_mode("developer")
        profile.sync()
        assert settings.AppSettings().ui_mode == "developer"
        assert window._resource_profile_combo.currentData() == "performance"
        assert task.read_bytes() == task_content
    finally:
        window.deleteLater()
        app.processEvents()


def test_toast_stack_fits_wrapped_warning_and_shrinks_after_dismissal(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication, QMainWindow

    from omnicrawler.gui.widgets.toast import ToastOverlay

    app = QApplication.instance() or QApplication([])
    window = QMainWindow()
    window.setStyleSheet("QLabel#toastMessage { font-size: 17px; }")
    window.resize(1000, 600)
    window.show()
    overlay = ToastOverlay(window)
    first = overlay.show_toast("未加载任务配置，使用默认更新源检查", duration=0)
    second = overlay.show_toast("正在检查更新……", duration=0)
    warning = overlay.show_toast(
        "检查更新失败：读取或校验更新源失败：域名解析到内网或保留地址：127.0.0.1\n"
        "请检查网络设置以及更新源域名的解析结果，然后重新检查更新。",
        kind="warning",
        duration=0,
    )
    assert first is not None and second is not None and warning is not None

    try:
        for width in (1000, 600):
            window.resize(width, 600)
            app.processEvents()
            for toast in (first, second, warning):
                assert overlay.rect().contains(toast.geometry())
                label = toast._msg_label
                assert label.height() >= label.heightForWidth(label.width())
            assert warning.geometry().bottom() < second.geometry().top()
            assert second.geometry().bottom() < first.geometry().top()

        stacked_height = overlay.height()
        warning._close_btn.click()
        warning._finish_close_after_timeout()
        app.processEvents()
        assert overlay.height() < stacked_height
        assert overlay.rect().contains(first.geometry())
        assert overlay.rect().contains(second.geometry())
    finally:
        window.deleteLater()
        app.processEvents()


def test_window_defers_close_until_auxiliary_thread_stops(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import QThread
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication

    from omnicrawler.gui.main import MainWindow

    monkeypatch.setattr(MainWindow, "_on_first_launch", lambda self: None)
    app = QApplication.instance() or QApplication([])
    window = MainWindow()
    window.show()
    thread = QThread(window)
    thread.start()
    QTest.qWait(25)

    window.close()

    assert window._close_after_background_jobs is True
    QTest.qWait(300)
    app.processEvents()
    assert not thread.isRunning()
    assert not window.isVisible()


def test_fresh_window_is_clean_until_user_changes_task_resources(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication, QMessageBox

    from omnicrawler.gui.main import MainWindow

    monkeypatch.setattr(MainWindow, "_on_first_launch", lambda self: None)
    app = QApplication.instance() or QApplication([])
    window = MainWindow()
    assert not window._config_delegate.has_unsaved_changes()
    window._config.resource_profile = (
        "performance" if window._config.resource_profile == "economy" else "economy"
    )
    assert window._config_delegate.has_unsaved_changes()
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Cancel)
    assert not window._config_delegate.confirm_unsaved_changes()
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Discard)
    assert window.close()
    app.processEvents()


def test_unsaved_window_close_preserves_recovery_draft(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from omnicrawler.gui.main import MainWindow

    monkeypatch.setattr(MainWindow, "_on_first_launch", lambda self: None)
    app = QApplication.instance() or QApplication([])
    window = MainWindow()
    calls: list[str] = []
    window._config_path = None
    monkeypatch.setattr(window._autosave, "stop", lambda: calls.append("stop"))
    monkeypatch.setattr(
        window._autosave, "delete_draft", lambda: calls.append("delete")
    )

    window.close()
    app.processEvents()

    assert calls == ["stop"]


def test_export_thread_reports_progress_periodically_not_for_every_row(tmp_path, monkeypatch):
    from omnicrawler.gui.views.result_table import ExportThread

    source = tmp_path / "records.csv"
    source.write_text("name\n" + "item\n" * 10_000, encoding="utf-8")

    class FakeSheet:
        title = ""

        @staticmethod
        def cell(*_args, **_kwargs):
            return None

    class FakeWorkbook:
        def __init__(self) -> None:
            self.active = FakeSheet()
            self.sheetnames = ["Sheet1"]

        @staticmethod
        def save(_path: str) -> None:
            return None

    monkeypatch.setitem(sys.modules, "openpyxl", SimpleNamespace(Workbook=FakeWorkbook))
    progress: list[int] = []
    completed: list[tuple[bool, str]] = []
    worker = ExportThread(source, tmp_path / "export.xlsx")
    worker.progress.connect(progress.append)
    worker.finished_signal.connect(lambda ok, message: completed.append((ok, message)))

    worker.run()

    assert progress == [10]
    assert completed == [(True, str(tmp_path / "export.xlsx"))]


def test_rebuild_project_components_keeps_new_components_alive(monkeypatch):
    """FINAL-G1 回归：重建项目组件必须销毁旧实例、保留新实例。

    原实现先重建后对 self._xxx（已指向新对象）deleteLater——新 TaskHistory
    在事件循环处理后即被销毁，后续访问抛 "Internal C++ object already
    deleted"，旧组件则整体泄漏。
    """
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from omnicrawler.gui.main import MainWindow

    monkeypatch.setattr(MainWindow, "_on_first_launch", lambda self: None)
    app = QApplication.instance() or QApplication([])
    window = MainWindow()
    old_history = window._task_history
    old_autosave = window._autosave

    window._rebuild_project_components()
    # deleteLater 在事件循环中执行；处理后旧对象被销毁、新对象必须存活
    app.processEvents()

    assert window._task_history is not old_history
    assert window._autosave is not old_autosave
    # 新组件 C++ 对象必须仍然可用
    window._task_history.load_history()
    window.deleteLater()
    app.processEvents()


def test_export_thread_xlsx_escapes_formula_injection(tmp_path, monkeypatch):
    """B10 result_table：XLSX 单元格值必须以 excel_safe 转义，防 CWE-1236。"""
    from omnicrawler.gui.views.result_table import ExportThread

    source = tmp_path / "records.csv"
    source.write_text("name\n=SUM(A1:A2)\nplain\n", encoding="utf-8")

    captured: list[list] = []
    workbooks: list = []

    class FakeSheet:
        title = ""

        def __init__(self) -> None:
            self.cells: list[list] = []

        def cell(self, row, column, value=None):
            while len(self.cells) < row:
                self.cells.append([])
            while len(self.cells[row - 1]) < column:
                self.cells[row - 1].append(None)
            if value is not None:
                self.cells[row - 1][column - 1] = value
            return self.cells[row - 1][column - 1]

    class FakeWorkbook:
        def __init__(self) -> None:
            self.active = FakeSheet()
            self.sheetnames = ["Sheet1"]
            workbooks.append(self)

        def create_sheet(self, _name):
            sheet = FakeSheet()
            sheet.title = _name
            self.sheetnames.append(_name)
            return sheet

        @staticmethod
        def save(_path: str) -> None:
            return None

    monkeypatch.setitem(sys.modules, "openpyxl", SimpleNamespace(Workbook=FakeWorkbook))
    worker = ExportThread(source, tmp_path / "export.xlsx")
    worker.finished_signal.connect(lambda ok, message: captured.append((ok, message)))
    worker.run()

    assert captured == [(True, str(tmp_path / "export.xlsx"))]
    assert workbooks, "ExportThread 应创建 Workbook"
    values = [cell for row in workbooks[0].active.cells for cell in row]
    assert "'=SUM(A1:A2)" in values
    assert "plain" in values


def test_editor_toolbar_works_from_monitor_home_and_results(monkeypatch):
    from datetime import datetime, timedelta

    import omnicrawler.gui.core.config_serializer as serializer

    class AdvancingClock:
        calls = 0

        @classmethod
        def now(cls):
            cls.calls += 1
            return datetime(2026, 10, 7) + timedelta(seconds=cls.calls)

    monkeypatch.setattr(serializer, "datetime", AdvancingClock)
    from PySide6.QtWidgets import QApplication

    from omnicrawler.gui.core.config_serializer import to_yaml
    from omnicrawler.gui.main import MainWindow
    from omnicrawler.gui.navigation import NavKey

    monkeypatch.setattr(MainWindow, "_on_first_launch", lambda self: None)
    app = QApplication.instance() or QApplication([])
    window = MainWindow()
    import yaml

    original = yaml.safe_load(to_yaml(window._config))
    original_task_id = window._config.task_id
    try:
        for page_key in ("monitor", "home", "results"):
            page = _nav_row(window, page_key)
            window._nav.setCurrentRow(page)
            window._toggle_workspace_editor()
            assert window._nav.currentRow() == _nav_row(window, NavKey.YAML_EDITOR)
            assert window._toggle_btn.text() == "⇄ 工作台"
            assert yaml.safe_load(to_yaml(window._config)) == original
            assert window._config.task_id == original_task_id
            window._toggle_workspace_editor()
            assert window._nav.currentRow() == _nav_row(window, NavKey.WORKSPACE)
            assert window._toggle_btn.text() == "⇄ 编辑器"
        # Navigation remains available while the worker owns its saved run copy;
        # merely opening the editor must not change that copy or current draft.
        window._task_runner._state = "running"
        window._nav.setCurrentRow(_nav_row(window, NavKey.MONITOR))
        window._toggle_workspace_editor()
        assert window._nav.currentRow() == _nav_row(window, NavKey.YAML_EDITOR)
        assert yaml.safe_load(to_yaml(window._config)) == original
        assert window._config.task_id == original_task_id
    finally:
        window._task_runner._state = "idle"
        window.close()
        window.deleteLater()
        app.processEvents()


@pytest.mark.parametrize("terminal,expected", [("succeeded", 100), ("finished", 100),
                                              ("partial_success", 33), ("failed", 33), ("cancelled", 33)])
def test_terminal_progress_matches_completion_and_ignores_late_updates(tmp_path, terminal, expected):
    from PySide6.QtWidgets import QApplication, QLabel, QProgressBar, QPushButton, QWidget

    from omnicrawler.gui.core.run_states import is_delivered, is_success
    from omnicrawler.gui.delegates.run_controller import RunController
    app = QApplication.instance() or QApplication([])
    owner = QWidget()
    loaded = []
    opened = []
    exported = []
    history = []
    # Exercise the real delegate and progress widget with explicit Qt ownership.
    # Full MainWindow execution is covered by the native desktop acceptance.
    window = SimpleNamespace(
        _progress_bar=QProgressBar(owner), _progress_url_label=QLabel(owner),
        _status_indicator=SimpleNamespace(state="idle"), _monitor_status=SimpleNamespace(state="idle"),
        _status_text=QLabel(owner), _monitor_status_text=QLabel(owner),
        _run_btn=QPushButton(owner), _stop_btn=QPushButton(owner), _pause_btn=QPushButton(owner),
        _task_elapsed_timer=None, _running_task_id=None, _project_root=tmp_path,
        _config=SimpleNamespace(task_id="a", workspace="old-a", download=SimpleNamespace(output_dir="downloads-a")),
        _task_history=SimpleNamespace(update_record=lambda *args: history.append(args)),
        _settings=SimpleNamespace(auto_open_result=True, sound_enabled=False, markdown_export_enabled=True),
        _task_runner=SimpleNamespace(delivery_workspace=tmp_path / "resolved-a"),
        _auto_load_results=lambda *args: loaded.append(args), _tray_icon=None,
        _open_result_folder=opened.append, _export_markdown=exported.append,
        _resource_monitor=SimpleNamespace(set_pid=lambda *_: None), _task_start_time=None,
    )
    controller = RunController(window)
    try:
        controller._capture_delivery()
        window._config = SimpleNamespace(task_id="b", workspace="b", download=SimpleNamespace(output_dir="downloads-b"))
        controller.on_task_state_changed("running")
        controller.on_progress(33, "https://example.test/last")
        controller.on_task_state_changed(terminal)
        assert history == [("a", terminal)]
        assert loaded == ([(tmp_path / "resolved-a", tmp_path / "resolved-a" / "downloads-a")] if is_delivered(terminal) else [])
        assert opened == exported == ([tmp_path / "resolved-a"] if is_success(terminal) else [])
        assert window._progress_bar.maximum() == 100 and window._progress_bar.value() == expected
        controller.on_progress(20, "https://example.test/late")
        assert window._progress_bar.value() == expected
        assert window._progress_url_label.text() == "https://example.test/last"
        controller.on_task_state_changed("running")
        controller.on_progress(12, "https://example.test/restarted")
        assert window._progress_bar.value() == 12
    finally:
        owner.close()
        owner.deleteLater()
        app.processEvents()
