"""高级 YAML 编辑器视图。

支持语法高亮、双向同步、差异对比、自动合并和格式化。
"""

from __future__ import annotations

import copy
import json
import logging
import re
import tempfile
from collections.abc import Iterator
from io import StringIO
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QSyntaxHighlighter,
    QTextCharFormat,
)
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)
from ruamel.yaml import YAML

from ..core.config_model import CrawlConfig
from ..core.config_serializer import format_yaml, from_yaml, load_yaml, to_yaml
from ..core.validator import validate_schema
from ..design_system import FONT_FAMILY_MONO, RADIUS, ThemeManager, scaled_font_px
from ..i18n import _
from ..widgets.help_tooltip import HelpTooltip

LOGGER = logging.getLogger(__name__)

# YAML 编辑器中可用但向导无对应控件的高级设置 help_id
_YAML_ONLY_HELP_IDS = (
    "crawl.max_depth", "http.user_agent", "http.timeout",
    "browser.headless", "browser.actions", "extract.mode",
    "robots", "workspace", "schedule", "recovery", "export",
)


class YamlHighlighter(QSyntaxHighlighter):
    """YAML 语法高亮器。颜色跟随设计令牌主题。"""

    def __init__(self, parent: QObject) -> None:
        super().__init__(parent)
        self._refresh_formats()
        ThemeManager.instance().theme_changed.connect(self._on_theme_changed)

    def _refresh_formats(self) -> None:
        """从设计令牌刷新高亮格式。"""
        t = ThemeManager.instance().tokens
        # 注释
        self._comment_fmt = QTextCharFormat()
        self._comment_fmt.setForeground(QColor(t.muted))
        # 键
        self._key_fmt = QTextCharFormat()
        self._key_fmt.setForeground(QColor(t.primary))
        # 字符串值
        self._string_fmt = QTextCharFormat()
        self._string_fmt.setForeground(QColor(t.success))
        # 数字/布尔
        self._value_fmt = QTextCharFormat()
        self._value_fmt.setForeground(QColor(t.warning))
        # 列表标记
        self._list_fmt = QTextCharFormat()
        self._list_fmt.setForeground(QColor(t.info))

    def _on_theme_changed(self, *_args: object) -> None:
        self._refresh_formats()

    def highlightBlock(self, text: str | None) -> None:
        if text is None:
            return
        # 注释
        if text.strip().startswith("#"):
            self.setFormat(0, len(text), self._comment_fmt)
            return

        # 键值对
        import re
        # 键: 值
        for match in re.finditer(r"^(\s*)([\w_-]+)(\s*:\s*)(.*?)$", text):
            indent = match.group(1)
            key = match.group(2)
            colon = match.group(3)
            value = match.group(4)

            start = match.start()
            key_start = start + len(indent)
            self.setFormat(key_start, len(key), self._key_fmt)
            self.setFormat(key_start + len(key), len(colon), self._comment_fmt)

            # 值着色
            if value.strip():
                val_start = key_start + len(key) + len(colon)
                stripped = value.strip()
                if stripped in ("true", "false", "yes", "no", "on", "off"):
                    self.setFormat(val_start, len(value), self._value_fmt)
                elif stripped.lstrip("-").isdigit() or re.match(r"^\d+\.?\d*$", stripped):
                    self.setFormat(val_start, len(value), self._value_fmt)
                else:
                    self.setFormat(val_start, len(value), self._string_fmt)

        # 列表项
        for match in re.finditer(r"^\s*-\s+", text):
            self.setFormat(match.start(), match.end() - match.start(), self._list_fmt)


class DiffDialog(QDialog):
    """差异对比对话框。

    列出编辑器与表单之间的所有差异字段，提供四种操作模式。
    """

    def __init__(
        self,
        diffs: list[tuple[str, str, str]],  # (key, editor_value, form_value)
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setAccessibleName(_("差异对比"))
        self.setWindowTitle(_("配置差异对比"))
        self.setMinimumSize(700, 400)

        layout = QVBoxLayout(self)

        layout.addWidget(QLabel(
            _("以下字段与上次载入或保存的基线存在差异，请选择如何处理:")
        ))

        self._table = QTableWidget(len(diffs), 4)
        self._table.setHorizontalHeaderLabels([
            _("字段"), _("编辑器值"), _("基线值"), _("采用")
        ])
        header = self._table.horizontalHeader()
        assert header is not None
        header.setStretchLastSection(False)
        self._table.setColumnWidth(2, 160)

        for i, (key, editor_val, form_val) in enumerate(diffs):
            self._table.setItem(i, 0, QTableWidgetItem(key))
            self._table.setItem(i, 1, QTableWidgetItem(editor_val))
            self._table.setItem(i, 2, QTableWidgetItem(form_val))
            choice = QTableWidgetItem(_("表单"))
            self._table.setItem(i, 3, choice)

        self._table.cellClicked.connect(self._toggle_choice)
        layout.addWidget(self._table)

        # 批量操作按钮
        btn_layout = QHBoxLayout()

        auto_merge_btn = QPushButton(_("自动合并（推荐）"))
        auto_merge_btn.clicked.connect(self._auto_merge)
        btn_layout.addWidget(auto_merge_btn)

        all_editor_btn = QPushButton(_("全部选编辑器"))
        all_editor_btn.clicked.connect(lambda: self._set_all(_("编辑器")))
        btn_layout.addWidget(all_editor_btn)

        all_form_btn = QPushButton(_("全部选表单"))
        all_form_btn.clicked.connect(lambda: self._set_all(_("表单")))
        btn_layout.addWidget(all_form_btn)

        btn_layout.addStretch()
        layout.addLayout(btn_layout)

        # 确认按钮
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self._diffs = diffs
        self._choices: dict[str, str] = {key: "form" for key, _, _ in diffs}

    def get_choices(self) -> dict[str, str]:
        """返回每个字段的选择 ('editor' 或 'form')。"""
        return dict(self._choices)

    def _toggle_choice(self, row: int, col: int) -> None:
        """切换选择。"""
        if col != 3:
            return
        choice_item = self._table.item(row, 3)
        assert choice_item is not None
        current = choice_item.text()
        new_val = _("编辑器") if current == _("表单") else _("表单")
        choice_item.setText(new_val)
        key_item = self._table.item(row, 0)
        assert key_item is not None
        key = key_item.text()
        if key in self._choices:
            self._choices[key] = "editor" if new_val == _("编辑器") else "form"

    def _auto_merge(self) -> None:
        """自动合并：新增字段用编辑器值，冲突以表单为准。"""
        for row in range(self._table.rowCount()):
            editor_item = self._table.item(row, 1)
            assert editor_item is not None
            editor_item.text()
            form_item = self._table.item(row, 2)
            assert form_item is not None
            form_val = form_item.text()
            choice = _("表单") if form_val else _("编辑器")
            choice_item = self._table.item(row, 3)
            assert choice_item is not None
            choice_item.setText(choice)
            key_item = self._table.item(row, 0)
            assert key_item is not None
            key = key_item.text()
            if key in self._choices:
                self._choices[key] = "form" if form_val else "editor"

    def _set_all(self, choice: str) -> None:
        """全部采用某种值。"""
        for row in range(self._table.rowCount()):
            choice_item = self._table.item(row, 3)
            assert choice_item is not None
            choice_item.setText(choice)
            key_item = self._table.item(row, 0)
            assert key_item is not None
            key = key_item.text()
            if key in self._choices:
                self._choices[key] = "editor" if choice == _("编辑器") else "form"


_MISSING = object()
# Resolve labels when a diff opens, not when this module is imported.
_FIELD_LABELS = {
    ("project", "name"): lambda: _("项目名"),
    ("project", "workspace"): lambda: _("工作区"),
    ("source", "kind"): lambda: _("网站类型"),
    ("source", "seeds"): lambda: _("种子 URL"),
    ("crawl", "max_pages"): lambda: _("最大页数"),
    ("crawl", "concurrency"): lambda: _("并发数"),
    ("http", "delay_seconds"): lambda: _("请求延迟"),
    ("http", "user_agent"): lambda: _("用户代理"),
    ("download", "enabled"): lambda: _("下载开关"),
    ("download", "extensions"): lambda: _("文件扩展名"),
}


def _yaml_changes(
    before: Any, after: Any, path: tuple[Any, ...] = (),
) -> Iterator[tuple[str, tuple[Any, ...], Any, Any]]:
    # Keep path segments (not a split dotted string): a literal key can itself contain a dot.
    if isinstance(before, dict) and isinstance(after, dict):
        for k in sorted(set(before) | set(after), key=str):
            yield from _yaml_changes(before.get(k, _MISSING), after.get(k, _MISSING), (*path, k))
    elif before is _MISSING or after is _MISSING or before != after or (
        isinstance(before, bool) != isinstance(after, bool)
    ):
        label = _FIELD_LABELS[path]() if path in _FIELD_LABELS else "/" + "/".join(
            str(key).replace("~", "~0").replace("/", "~1") for key in path
        )
        yield label, path, before, after


def _display_yaml_value(value: Any) -> str:
    return "" if value is _MISSING else json.dumps(value, ensure_ascii=False, default=str)


class YamlEditor(QWidget):
    """高级 YAML 编辑器视图。

    功能：
    - 语法高亮
    - 双向同步（防抖 300ms/500ms）
    - 差异对比与自动合并
    - 一键格式化
    - Schema 校验
    - 外部文件修改检测
    """

    config_changed = Signal()  # 编辑器内容变更后
    sync_to_form = Signal(object)  # 同步到表单 (CrawlConfig)
    sync_status = Signal(str)  # 状态栏消息

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAccessibleName(_("YAML 编辑器"))
        self._updating = False
        self._pending_validation = False
        # P2-4：文本相对最近一次权威快照(diff 基线)，用于动态启停差异按钮
        self._baseline_text = ""
        self._config: CrawlConfig | None = None
        self._filepath: Path | None = None
        self._file_stamp: tuple[int, int] | None = None
        self._external_temp: tempfile.TemporaryDirectory | None = None
        self._file_baseline = ""
        self._rendered_model: str | None = None
        self._external_check_timer = QTimer(self)
        self._external_check_timer.timeout.connect(self._check_external_change)
        self._external_check_timer.setInterval(2000)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        # 工具栏
        toolbar = QHBoxLayout()

        self._sync_to_form_btn = QPushButton(_("→ 同步到表单"))
        self._sync_to_form_btn.clicked.connect(self._do_sync_to_form)
        self._sync_to_form_btn.setToolTip(_("将编辑器内容解析后同步到向导表单"))
        toolbar.addWidget(self._sync_to_form_btn)

        self._diff_btn = QPushButton(_("显示差异"))
        self._diff_btn.clicked.connect(self._show_diff)
        self._diff_btn.setEnabled(False)
        toolbar.addWidget(self._diff_btn)

        format_btn = QPushButton(_("格式化"))
        format_btn.clicked.connect(self._format_yaml)
        toolbar.addWidget(format_btn)

        open_external_btn = QPushButton(_("系统编辑器打开"))
        open_external_btn.clicked.connect(self._open_external)
        toolbar.addWidget(open_external_btn)

        toolbar.addStretch()

        self._status_label = QLabel(_("就绪"))
        self._status_label.setObjectName("muted")
        toolbar.addWidget(self._status_label)

        layout.addLayout(toolbar)

        # 高级设置帮助引用行（YAML 专属字段的 HelpTooltip 绑定）
        help_row = QHBoxLayout()
        help_row.setContentsMargins(0, 0, 0, 0)
        help_row.addWidget(QLabel(_("YAML 字段帮助:")))
        for help_id in _YAML_ONLY_HELP_IDS:
            help_row.addWidget(HelpTooltip(help_id))
        help_row.addStretch()
        layout.addLayout(help_row)

        # 编辑器
        self._editor = QPlainTextEdit()
        self._editor.setObjectName("yamlCodeEditor")
        self._editor.setProperty("codeEditor", True)
        self._editor.setFont(QFont(FONT_FAMILY_MONO.split(", ")[0], 11))
        self._editor.textChanged.connect(self._on_editor_changed)
        self._highlighter = YamlHighlighter(self._editor.document())
        self._apply_editor_style()
        ThemeManager.instance().theme_changed.connect(self._apply_editor_style)
        layout.addWidget(self._editor)

        # 防抖定时器
        self._sync_timer = QTimer(self)
        self._sync_timer.setSingleShot(True)
        self._sync_timer.timeout.connect(self._try_sync_from_editor)

    # ---- 公共 API ----

    def set_config(self, config: CrawlConfig) -> None:
        """从配置对象更新编辑器内容。"""
        self._sync_timer.stop()
        self._pending_validation = False
        self._rendered_model = None
        self._editor.document().setModified(False)
        self.update_from_config(config)
        self._baseline_text = self._editor.toPlainText()
        self._sync_diff_btn_state()

    def has_pending_edit(self) -> bool:
        return self._pending_validation or self._editor.document().isModified()

    def flush_pending_edit(self) -> bool:
        if self.has_pending_edit():
            self._sync_timer.stop()
            self._try_sync_from_editor()
        return not self.has_pending_edit()

    def _config_from_editor(self, text: str) -> CrawlConfig:
        config = from_yaml(text)
        # Legacy source files can have no persisted identity at all. Editing a
        # selector or comment must not create a new task on every debounce.
        project = config.passthrough.get("project")
        explicit = isinstance(project, dict) and project.get("task_id")
        if self._config and not explicit and not re.search(r"^\s*#\s*task_id:\s*[a-f0-9-]+\s*$", text, re.M):
            config.task_id = self._config.task_id
        return config

    def get_config(self) -> CrawlConfig | None:
        """获取当前编辑器中的配置。"""
        try:
            return self._config_from_editor(self._editor.toPlainText())
        except Exception as exc:  # noqa: BLE001 - 编辑器内容可能随时是半成品
            # 解析失败时返回 None；留痕只为排查 GUI 状态不同步时能区分
            # 「编辑器里就是坏的」与「同步逻辑没跑」。
            LOGGER.warning(_("编辑器 YAML 解析失败：%s"), exc)
            return None

    def update_from_config(self, config: CrawlConfig) -> None:
        """从表单配置同步到编辑器（由表单变更触发）。"""
        if self._updating or self.has_pending_edit():
            return
        initial = self._config is None
        self._updating = True
        try:
            self._config = config
            self._update_editor_from_config()
        finally:
            self._updating = False
        if initial:
            self._baseline_text = self._editor.toPlainText()
        self._sync_diff_btn_state()

    def bind_document_path(self, filepath: Path | None) -> None:
        """Bind the watched file only to the newly active document or explicit save."""
        self._external_check_timer.stop()
        self._external_temp = None
        self._filepath = filepath.resolve() if filepath is not None else None
        self._file_stamp = None
        if self._filepath and self._filepath.is_file():
            # Match the actual opened document, including its comments and layout.
            raw = self._filepath.read_text(encoding="utf-8-sig")
            self.set_yaml_text(raw)
            self._baseline_text = self._editor.toPlainText()
            self._sync_diff_btn_state()
            info = self._filepath.stat()
            self._file_stamp = info.st_mtime_ns, info.st_size
            self._external_check_timer.start()
        self._file_baseline = self._editor.toPlainText()

    def load_file(self, filepath: Path) -> bool:
        """Read and validate before replacing the visible editor or its model."""
        try:
            config = load_yaml(filepath)
            errors, _warnings = validate_schema(config.passthrough)
            if errors:
                raise ValueError("; ".join(map(str, errors)))
            scratch = self._external_temp
            self.set_config(config)  # Includes stable identity for legacy YAML without an explicit ID.
            self.bind_document_path(filepath)
            if scratch and filepath.parent == Path(scratch.name):
                self._external_temp = scratch
            self.sync_to_form.emit(config)
            self.config_changed.emit()
            return True
        except Exception as e:
            QMessageBox.critical(self, _("加载失败"), str(e))
            return False

    def set_yaml_text(self, text: str) -> None:
        """直接设置 YAML 文本。"""
        if self._updating:
            return
        self._updating = True
        current = self._editor.toPlainText()
        if current != text:
            cursor = self._editor.textCursor()
            self._editor.setPlainText(text)
            self._editor.setTextCursor(cursor)
        self._updating = False

    # ---- 内部方法 ----

    def _update_editor_from_config(self) -> None:
        """从 CrawlConfig 生成 YAML 并更新编辑器。"""
        if self._config is None:
            return
        try:
            yaml_str = to_yaml(self._config, include_generated_header=False)
            if self._rendered_model != yaml_str:
                if self._editor.toPlainText() != yaml_str:
                    self._editor.setPlainText(yaml_str)
                self._rendered_model = yaml_str
        except Exception as e:
            self.sync_status.emit(_(f"生成 YAML 失败: {e}"))

    def _sync_diff_btn_state(self) -> None:
        """按「相对 diff 基线」动态启停差异按钮；无差异自动回灰（P2-4）。"""
        if self._diff_btn is None:
            return
        self._diff_btn.setEnabled(self._editor.toPlainText() != self._baseline_text)

    def _on_editor_changed(self) -> None:
        """编辑器内容变更处理。"""
        if self._updating:
            # Rendering or debouncing an edit does not replace the document baseline.
            self._sync_diff_btn_state()
            return
        self._pending_validation = True
        self._editor.document().setModified(True)
        self._sync_diff_btn_state()
        self._sync_timer.start(500)  # 500ms 防抖

    def _try_sync_from_editor(self) -> None:
        """尝试从编辑器同步到表单。"""
        yaml_text = self._editor.toPlainText()
        try:
            config = self._config_from_editor(yaml_text)
            # 2026-09-24：同步校验覆盖**全部段**（此前只手工重造 project/source 两段，
            # 编辑器里其他段写错不会标红——验收条件未闭环型缺陷，测试与 lint 均不报）。
            # passthrough = from_yaml 存下的完整原始 dict；validate_schema 自带
            # ALLOWED_TOP_KEYS 白名单与各段检查，天然支持逐段放开。
            errors, warnings = validate_schema(config.passthrough)
            if errors:
                for err in errors:
                    self._set_editor_error_style()
                    self.sync_status.emit(_(f"YAML 校验失败: {err}"))
                return

            # 成功：恢复正常样式
            self._apply_editor_style()
            self.sync_status.emit(_("已同步"))
            self._config = config
            self._rendered_model = to_yaml(config, include_generated_header=False)
            self.sync_to_form.emit(config)
            self._pending_validation = False
            self._editor.document().setModified(False)

        except Exception as e:
            self._set_editor_error_style()
            self.sync_status.emit(_(f"YAML 解析错误: {e}"))

    def _do_sync_to_form(self) -> None:
        """手动触发同步到表单。"""
        self._try_sync_from_editor()

    def _apply_editor_style(self, *_args: object) -> None:
        """从设计令牌生成编辑器正常样式，自动跟随主题。"""
        t = ThemeManager.instance().tokens
        self._editor.setStyleSheet(f"""
            QPlainTextEdit#yamlCodeEditor {{
                background-color: {t.code_bg};
                color: {t.code_fg};
                border: 1px solid {t.code_border};
                border-radius: {RADIUS["sm"]}px;
                font-family: {FONT_FAMILY_MONO};
                font-size: {scaled_font_px("small")}px;
            }}
        """)

    def _set_editor_error_style(self) -> None:
        """编辑器错误状态样式（使用 danger 令牌）。"""
        t = ThemeManager.instance().tokens
        self._editor.setStyleSheet(f"""
            QPlainTextEdit#yamlCodeEditor {{
                background-color: {t.danger_bg};
                color: {t.code_fg};
                border: 2px solid {t.danger};
                border-radius: {RADIUS["sm"]}px;
                font-family: {FONT_FAMILY_MONO};
                font-size: {scaled_font_px("small")}px;
            }}
        """)

    def _show_diff(self) -> None:
        """显示编辑器与表单的差异。"""
        if self._config is None:
            return

        try:
            baseline = from_yaml(self._baseline_text).passthrough
            edited = from_yaml(self._editor.toPlainText()).passthrough
        except Exception:
            QMessageBox.warning(self, _("无法对比"), _("编辑器中的 YAML 格式无效，无法对比差异。"))
            return
        diffs = self._diff_rows(baseline, edited)
        if not diffs:
            QMessageBox.information(self, _("无差异"), _("配置字段与上次载入或保存时完全一致。"))
            return
        dialog = DiffDialog(diffs, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._apply_choices(dialog.get_choices())

    @staticmethod
    def _diff_rows(baseline: dict[str, Any], edited: dict[str, Any]) -> list[tuple[str, str, str]]:
        return [(label, _display_yaml_value(new), _display_yaml_value(old))
                for label, _, old, new in _yaml_changes(baseline, edited)]

    def _compute_diffs(
        self, form_config: CrawlConfig, editor_config: CrawlConfig
    ) -> list[tuple[str, str, str]]:
        return self._diff_rows(
            from_yaml(to_yaml(form_config, include_generated_header=False)).passthrough,
            from_yaml(to_yaml(editor_config, include_generated_header=False)).passthrough,
        )

    def _apply_choices(self, choices: dict[str, str]) -> None:
        try:
            baseline = from_yaml(self._baseline_text).passthrough
            edited = from_yaml(self._editor.toPlainText()).passthrough
            merged = copy.deepcopy(baseline)
            for label, path, _old, new in _yaml_changes(baseline, edited):
                if choices.get(label) != "editor":
                    continue
                parent = merged
                for segment in path[:-1]:
                    parent = parent[segment]
                if new is _MISSING:
                    parent.pop(path[-1])
                else:
                    parent[path[-1]] = copy.deepcopy(new)
            buf = StringIO()
            YAML().dump(merged, buf)
            config = self._config_from_editor(buf.getvalue())
            errors, _warnings = validate_schema(config.passthrough)
            if errors:
                raise ValueError("; ".join(map(str, errors)))
        except (TypeError, ValueError, KeyError) as exc:
            self.sync_status.emit(_("无法合并: {}").format(exc))
            return
        self._sync_timer.stop()
        self.set_yaml_text(buf.getvalue())
        self._pending_validation = False
        self._editor.document().setModified(False)
        self._config = config
        self._rendered_model = to_yaml(config, include_generated_header=False)
        self.sync_to_form.emit(config)
        self._sync_diff_btn_state()
        self.sync_status.emit(_("已按选择合并字段"))

    def _format_yaml(self) -> None:
        """格式化 YAML。"""
        try:
            formatted = format_yaml(self._editor.toPlainText())
            self._editor.setPlainText(formatted)
            self.sync_status.emit(_("已格式化"))
        except Exception as e:
            self.sync_status.emit(_(f"格式化失败: {e}"))

    def _open_external(self) -> None:
        """在系统编辑器中打开。"""
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices
        if self._filepath is None:
            self._external_temp = tempfile.TemporaryDirectory(prefix="omnicrawler-yaml-", ignore_cleanup_errors=True)
            self._filepath = Path(self._external_temp.name) / "task.yaml"
            self._file_baseline = self._editor.toPlainText()
            self._filepath.write_text(self._file_baseline, encoding="utf-8")
            info = self._filepath.stat()
            self._file_stamp = info.st_mtime_ns, info.st_size
            self._external_check_timer.start()
        elif not self._filepath.is_file():
            QMessageBox.warning(self, _("无法打开"), _("任务文件已不存在，请先另存为。"))
            return
        elif self._editor.toPlainText() != self._file_baseline:
            # Never replace the actual task with an unreviewed editor buffer, or open stale disk bytes.
            QMessageBox.warning(self, _("有未保存的修改"), _("请先保存当前 YAML，再用系统编辑器打开。"))
            return
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._filepath))):
            self.sync_status.emit(_("系统编辑器无法打开任务文件。"))

    def _check_external_change(self) -> None:
        """检查外部文件是否被修改。"""
        if not self._filepath or not self._filepath.is_file():
            return
        try:
            info = self._filepath.stat()
            stamp = info.st_mtime_ns, info.st_size
            if stamp != self._file_stamp:
                self._file_stamp = stamp
                reply = QMessageBox.question(
                    self, _("文件已修改"),
                    _("配置文件已被外部程序修改。重新加载会替换当前编辑器中的修改，是否继续？"),
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                if reply == QMessageBox.StandardButton.Yes:
                    self.load_file(self._filepath)
        except Exception as exc:  # noqa: BLE001 - 外部改动探测失败不得打断编辑，但必须留痕
            LOGGER.warning("external change check failed for %s: %s", self._filepath, exc)
