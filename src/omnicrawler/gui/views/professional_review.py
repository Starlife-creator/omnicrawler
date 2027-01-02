"""Evidence viewer: deep-dive into a single record from the results table.

从「结果与复核」页面的结果列表中点击某条记录后跳入，
展示该条记录的完整字段、原始证据和置信度信息。

Phase 2 落地：完整证据链展示（原始数据 + 字段表格 + 置信度 + 风险指示）。
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QSignalBlocker, Qt, Signal, Slot
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from ...core.field_display import descriptor_display_value, scalar_tooltip_kind
from ...review.companion_field_display import inspect_display_field
from ...review.field_trace import FieldTrace, inspect_field
from ...review.review_workbench import ReviewField, ReviewItem
from ...security.redaction import redact_log_text
from ..design_system import FONT_FAMILY_MONO, RADIUS, ThemeManager, scaled_font_px
from ..i18n import _

if TYPE_CHECKING:
    from ...state.capsule_store import CapsuleStore


def _confidence_color(confidence: float) -> QColor:
    """置信度 → 主题语义色：绿(高) → 琥珀(中) → 红(低)。"""
    tokens = ThemeManager.instance().tokens
    if confidence >= 0.9:
        return QColor(tokens.success)
    elif confidence >= 0.5:
        return QColor(tokens.warning)
    else:
        return QColor(tokens.danger)


def _risk_color(score: float) -> QColor:
    """风险评分 → 主题语义色：绿(低) → 琥珀(中) → 红(高)。"""
    tokens = ThemeManager.instance().tokens
    if score <= 20:
        return QColor(tokens.success)
    elif score <= 80:
        return QColor(tokens.warning)
    else:
        return QColor(tokens.danger)


def _origin_label(origin: str) -> str:
    """来源代码 → 中文标签。"""
    return {"raw": _("原始值"), "rule": _("规则"), "ai": "AI", "human": _("人工")}.get(origin, origin)


def _trace_label(trace: FieldTrace) -> str:
    return {
        "field": _("字段轨迹"), "history": _("转换前轨迹"), "row": _("仅行级"),
        "missing": _("未提取"), "conflict": _("证据不一致"),
    }[trace.level]


def _field_confidence(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and 0 <= value <= 1 else None


def _build_review_item(record: dict[str, Any]) -> ReviewItem:
    """从 JSONL 记录构建 ReviewItem。"""
    record_id = str(record.get("record_id", ""))
    source_url = str(record.get("source_url", record.get("url", "")))

    fields: list[ReviewField] = []
    raw_data = record.get("data")
    data: dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}
    field_values = record.get("field_values", record.get("fields"))
    if not field_values and data:
        field_values = data.get("field_values") or data.get("fields") or {}
    raw_pages = data.get("field_pages")
    raw_regions = data.get("field_regions")
    field_pages: dict[str, Any] = raw_pages if isinstance(raw_pages, dict) else {}
    field_regions: dict[str, Any] = raw_regions if isinstance(raw_regions, dict) else {}

    def _page(name: str, descriptor: dict[str, Any]) -> Any:
        page = descriptor.get("page_no", descriptor.get("page"))
        if page is None:
            page = field_pages.get(name)
        if page is None:
            region = field_regions.get(name)
            page = region.get("page_no") if isinstance(region, dict) else None
        return page

    def _field_evidence(descriptor: dict[str, Any]) -> str:
        text = str(descriptor.get("evidence", ""))
        if "raw" in descriptor:
            raw_text = f"原始值: {descriptor['raw']}"
            text = f"{text}；{raw_text}" if text else raw_text
        return text[:300]

    if isinstance(field_values, list):
        for fv in field_values:
            if isinstance(fv, dict):
                name = str(fv.get("field_name", fv.get("name", "?")))
                fields.append(ReviewField(
                    name=name,
                    value=descriptor_display_value(fv),
                    origin=fv.get("extraction_method", fv.get("origin", "raw")),  # type: ignore[arg-type]
                    evidence=_field_evidence(fv),
                    confidence=_field_confidence(fv.get("confidence")),
                    page=_page(name, fv),
                ))
    elif isinstance(field_values, dict):
        for name, fv in field_values.items():
            if isinstance(fv, dict):
                fields.append(ReviewField(
                    name=name,
                    value=descriptor_display_value(fv),
                    origin=fv.get("extraction_method", fv.get("origin", "raw")),  # type: ignore[arg-type]
                    evidence=_field_evidence(fv),
                    confidence=_field_confidence(fv.get("confidence")),
                    page=_page(name, fv),
                ))

    if not fields and isinstance(record.get("data"), dict):
        evidence = record.get("evidence", {})
        evidence = evidence if isinstance(evidence, dict) else {}
        for name, value in record["data"].items():
            trace = evidence.get(name, {})
            trace = trace if isinstance(trace, dict) else {}
            fields.append(ReviewField(name=name, value=value, origin="raw",
                                      evidence=json.dumps(trace, ensure_ascii=False),
                                      confidence=_field_confidence(trace.get("confidence"))))

    raw_evidence = record.get("evidence", {})
    quality = raw_evidence.get("_quality", {}) if isinstance(raw_evidence, dict) else {}
    quality = quality if isinstance(quality, dict) else {}
    existing = {item.name for item in fields}
    for name in quality.get("missing_fields", []):
        if isinstance(name, str) and name not in existing:
            fields.append(ReviewField(name=name, value=None, origin="raw",
                                      evidence=_("未提取字段；请检查原文与提取规则"), confidence=None))
            existing.add(name)

    return ReviewItem(
        record_id=record_id,
        source_url=source_url,
        fields=fields,
        missing_required=tuple(quality.get("missing_required", record.get("missing_required", ()))),
        rule_conflicts=int(record.get("rule_conflicts", 0)),
        ai_conflicts=int(record.get("ai_conflicts", 0)),
        structure_drift=float(record.get("structure_drift", 0.0)),
        ocr_quality=float(record.get("ocr_quality", 1.0)),
        duplicate=bool(record.get("duplicate", False)),
        pending_deletion=bool(record.get("pending_deletion", False)),
    )


class EvidenceView(QWidget):
    """证据查看器视图。

    从结果列表一键跳入，展示单条记录的完整证据链：
    - 顶部：记录信息栏 + 风险评分
    - 左栏：原始 JSON 证据
    - 右栏：字段详情表格（值 / 来源 / 证据 / 置信度）
    """

    # 返回结果列表信号
    back_to_results = Signal()

    def __init__(
        self,
        workspace: Path | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setAccessibleName(_("证据查看器"))

        self._current_item: ReviewItem | None = None
        self._raw_record: dict[str, Any] | None = None
        self._capsule_store: CapsuleStore | None = None  # 懒加载 CapsuleStore
        self._capsule_workspace = Path(workspace) if workspace else None
        self._requested_capsule_run: str | None = None

        self._setup_ui()
        self._apply_style()
        ThemeManager.instance().theme_changed.connect(self._apply_style)

    # ── UI 搭建 ────────────────────────────────────────────────
    def _setup_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 16, 20, 16)
        root.setSpacing(12)

        # 顶部：返回按钮 + 导出 + 标题
        top_bar = QHBoxLayout()
        self._back_btn = QPushButton(_("← 返回结果列表"))
        self._back_btn.clicked.connect(self._on_back)
        top_bar.addWidget(self._back_btn)

        self._export_md_btn = QPushButton(_("导出 Markdown"))
        self._export_md_btn.setToolTip(_("将当前记录的完整证据链导出为 Markdown 文件"))
        self._export_md_btn.clicked.connect(self._export_markdown)
        top_bar.addWidget(self._export_md_btn)
        self._reprocess_btn = QPushButton(_("复核重提取候选"))
        self._reprocess_btn.setAccessibleName(_("复核重提取候选"))
        self._reprocess_btn.clicked.connect(self._review_reprocess)
        self._reprocess_btn.setEnabled(False)
        top_bar.addWidget(self._reprocess_btn)
        self._confirm_review_btn = QPushButton(_("确认缺证并关闭"))
        self._confirm_review_btn.setToolTip(_("保留原始质量证据并记录已确认的缺证观察"))
        self._confirm_review_btn.setEnabled(False)
        self._confirm_review_btn.clicked.connect(lambda: self._resolve_review("confirmed"))
        top_bar.addWidget(self._confirm_review_btn)
        self._ignore_review_btn = QPushButton(_("忽略待核"))
        self._ignore_review_btn.setToolTip(_("保留原始质量证据并记录忽略该待核项"))
        self._ignore_review_btn.setEnabled(False)
        self._ignore_review_btn.clicked.connect(lambda: self._resolve_review("ignored"))
        top_bar.addWidget(self._ignore_review_btn)
        top_bar.addStretch()

        self._record_title = QLabel("")
        # ★ 2026-12-01：记录标题在**顶栏**里，不是首页 hero ⇒ 用 pageTitle（22px）。
        self._record_title.setObjectName("pageTitle")
        top_bar.addWidget(self._record_title)
        top_bar.addStretch()
        root.addLayout(top_bar)

        # 记录信息栏
        info_card = QFrame()
        info_card.setProperty("card", True)
        info_layout = QHBoxLayout(info_card)
        info_layout.setContentsMargins(16, 10, 16, 10)
        info_layout.setSpacing(24)

        self._info_record_id = QLabel("")
        self._info_record_id.setObjectName("mutedLabel")
        info_layout.addWidget(self._info_record_id)

        self._info_source = QLabel("")
        self._info_source.setObjectName("mutedLabel")
        self._info_source.setWordWrap(True)
        info_layout.addWidget(self._info_source, 1)

        self._info_fields_count = QLabel("")
        self._info_fields_count.setObjectName("mutedLabel")
        info_layout.addWidget(self._info_fields_count)

        # 风险评分徽章
        self._risk_badge = QLabel("")
        self._risk_badge.setObjectName("riskBadge")
        self._risk_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._risk_badge.setFixedSize(80, 36)
        info_layout.addWidget(self._risk_badge)

        # 风险详情
        self._risk_details = QLabel("")
        self._risk_details.setObjectName("mutedLabel")
        info_layout.addWidget(self._risk_details)

        root.addWidget(info_card)

        # 主体：QSplitter 左证据 + 右表格
        splitter = QSplitter()
        splitter.setOrientation(Qt.Orientation.Horizontal)

        # ── 左栏：原始证据 ──
        left_panel = QFrame()
        left_panel.setProperty("card", True)
        left_layout = QVBoxLayout(left_panel)
        left_layout.setContentsMargins(12, 12, 12, 12)

        source_bar = QHBoxLayout()
        self._left_header = QLabel(_("原始证据"))
        self._left_header.setObjectName("sectionSubtitle")
        source_bar.addWidget(self._left_header, 1)
        self._raw_btn = QPushButton(_("查看整条 JSON"))
        self._raw_btn.setEnabled(False)
        self._raw_btn.clicked.connect(self._show_raw)
        source_bar.addWidget(self._raw_btn)
        left_layout.addLayout(source_bar)

        self._evidence_text = QTextEdit()
        self._evidence_text.setReadOnly(True)
        self._evidence_text.setPlaceholderText(_("选择一条记录以查看原始证据数据"))
        left_layout.addWidget(self._evidence_text, 1)

        splitter.addWidget(left_panel)

        # ── 右栏：字段详情表 ──
        right_panel = QFrame()
        right_panel.setProperty("card", True)
        right_layout = QVBoxLayout(right_panel)
        right_layout.setContentsMargins(12, 12, 12, 12)

        right_header = QLabel(_("字段详情 · 选择字段查看来源"))
        right_header.setObjectName("sectionSubtitle")
        right_layout.addWidget(right_header)

        self._field_table = QTableWidget()
        self._field_table.setColumnCount(5)
        self._field_table.setHorizontalHeaderLabels([_("字段"), _("值"), _("来源"), _("证据"), _("置信度")])
        h_header = self._field_table.horizontalHeader()
        assert h_header is not None
        h_header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        h_header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        h_header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        h_header.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        h_header.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        self._field_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self._field_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._field_table.setAlternatingRowColors(True)
        self._field_table.currentCellChanged.connect(self._show_field_source)
        v_header = self._field_table.verticalHeader()
        assert v_header is not None
        v_header.setVisible(False)
        right_layout.addWidget(self._field_table, 1)

        splitter.addWidget(right_panel)
        splitter.setStretchFactor(0, 2)
        splitter.setStretchFactor(1, 3)
        root.addWidget(splitter, 1)

        # ── 底部：证据胶囊时间线（S4，workspace 提供时启用）──
        self._capsule_box = QGroupBox(_("证据胶囊时间线"))
        capsule_layout = QVBoxLayout(self._capsule_box)
        cap_row = QHBoxLayout()
        cap_row.addWidget(QLabel(_("运行：")))
        self._cap_run_combo = QComboBox()
        self._cap_run_combo.setPlaceholderText(_("选择运行以查看时间线"))
        self._cap_run_combo.currentIndexChanged.connect(self._load_capsules)
        cap_row.addWidget(self._cap_run_combo, 1)
        self._btn_cap_refresh = QPushButton(_("刷新"))
        self._btn_cap_refresh.clicked.connect(self._refresh_capsules)
        cap_row.addWidget(self._btn_cap_refresh)
        capsule_layout.addLayout(cap_row)
        self._cap_table = QTableWidget(0, 4)
        self._cap_table.setHorizontalHeaderLabels([_("时间"), _("动作"), _("名称"), _("输出摘要")])
        cap_header = self._cap_table.horizontalHeader()
        assert cap_header is not None
        cap_header.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self._cap_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._cap_table.setMaximumHeight(180)
        capsule_layout.addWidget(self._cap_table)
        root.addWidget(self._capsule_box)
        self._capsule_box.setVisible(self._capsule_workspace is not None)

    # ── 胶囊时间线（S4）───────────────────────────────────
    def _capsule_store_ref(self) -> CapsuleStore | None:
        """懒加载 CapsuleStore（workspace/capsules）。"""
        if self._capsule_store is None and self._capsule_workspace is not None:
            from ...state.capsule_store import CapsuleStore

            self._capsule_store = CapsuleStore(self._capsule_workspace / "capsules")
        return self._capsule_store

    @Slot()
    def _refresh_capsules(self) -> None:
        """扫描 capsules/*.log 填充运行下拉 + 当前运行胶囊表。"""
        picker = self._cap_run_combo
        run_ids: list[str] = []
        if self._capsule_workspace is not None:
            capsules_dir = self._capsule_workspace / "capsules"
            if capsules_dir.is_dir():
                run_ids = sorted(
                    (p.stem for p in capsules_dir.glob("*.log") if p.is_file()), reverse=True
                )
        # A sorted filename isn't evidence of run identity. Refresh once, without
        # transiently loading the first entry or substituting it for a vanished run.
        with QSignalBlocker(picker):
            picker.clear()
            for run_id in run_ids:
                picker.addItem(run_id, run_id)
            picker.setCurrentIndex(picker.findData(self._requested_capsule_run))
        self._load_capsules()

    @Slot()
    def _load_capsules(self) -> None:
        self._cap_table.setRowCount(0)
        run_id = self._cap_run_combo.currentData()
        if not isinstance(run_id, str):
            return
        self._requested_capsule_run = run_id
        store = self._capsule_store_ref()
        if store is None:
            return
        try:
            capsules = store.read(run_id)
        except Exception:  # noqa: BLE001
            return
        for cap in capsules:
            row = self._cap_table.rowCount()
            self._cap_table.insertRow(row)
            self._cap_table.setItem(row, 0, QTableWidgetItem(str(cap.timestamp or "")))
            self._cap_table.setItem(row, 1, QTableWidgetItem(str(cap.action_type or "")))
            self._cap_table.setItem(row, 2, QTableWidgetItem(str(cap.action_name or "")))
            output = cap.output or {}
            summary = str(output.get("value", output.get("text", "")))[:120]
            self._cap_table.setItem(row, 3, QTableWidgetItem(summary))

    # ── 样式 ───────────────────────────────────────────────────
    def _apply_style(self, *_args: Any) -> None:
        t = ThemeManager.instance().tokens
        self.setStyleSheet(f"""
            QLabel#riskBadge {{
                font-size: {scaled_font_px("subtitle")}px;
                font-weight: 700;
                color: white;
                border-radius: {RADIUS["lg"]}px;
                padding: 4px;
            }}
            QTextEdit {{
                border: 1px solid {t.border};
                border-radius: {RADIUS["sm"]}px;
                padding: 8px;
                background: {t.surface};
                font-family: {FONT_FAMILY_MONO};
                font-size: {scaled_font_px("small")}px;
            }}
            QTableWidget {{
                border: 1px solid {t.border};
                border-radius: {RADIUS["sm"]}px;
                gridline-color: {t.border};
                background: {t.surface};
                font-size: {scaled_font_px("small")}px;
            }}
            QTableWidget::item {{
                padding: 4px 8px;
            }}
            QHeaderView::section {{
                background: {t.canvas};
                padding: 6px 8px;
                border: none;
                border-bottom: 2px solid {t.border};
                font-weight: 600;
                font-size: {scaled_font_px("small")}px;
                color: {t.text};
            }}
        """)

        # 主题切换时刷新置信度/风险徽章语义色
        if self._current_item is not None:
            self._render()

    # ── 公开接口 ───────────────────────────────────────────────
    @Slot(object)
    def show_record(self, record: dict[str, Any], *, focus_field: str | None = None) -> None:
        """从 JSONL 记录字典加载并展示完整证据链。"""
        self._raw_record = record
        self._current_item = _build_review_item(record)
        run_id = record.get("run_id")
        self._requested_capsule_run = run_id if isinstance(run_id, str) else None
        self._cap_run_combo.setCurrentIndex(self._cap_run_combo.findData(self._requested_capsule_run))
        self._reprocess_btn.setEnabled(bool(record.get("record_id")) and self._capsule_workspace is not None)
        raw_evidence = record.get("evidence")
        evidence: dict[str, Any] = raw_evidence if isinstance(raw_evidence, dict) else {}
        raw_review = evidence.get("_review")
        review: dict[str, Any] = raw_review if isinstance(raw_review, dict) else {}
        pending = bool(record.get("record_id")) and self._capsule_workspace is not None and not review.get("resolution")
        self._confirm_review_btn.setEnabled(pending)
        self._ignore_review_btn.setEnabled(pending)
        self._render()
        if focus_field is not None:
            for row, field in enumerate(self._current_item.fields):
                if field.name == focus_field:
                    self._field_table.setCurrentCell(row, 0)
                    return
            trace = inspect_field(record, focus_field, None)
            if trace.level == "missing":
                self._evidence_text.setPlainText(_("字段 {0} 在该记录中未提取，不等于显式 null。").format(focus_field))

    def set_workspace(self, workspace: Path | None) -> None:
        """Start a fresh selection, even on a reused workspace. A dropped CSV has none."""
        self._capsule_workspace = workspace
        self._capsule_store = None
        self.clear()
        self._capsule_box.setVisible(workspace is not None)

    def _resolve_review(self, decision: str) -> None:
        if self._capsule_workspace is None or self._raw_record is None:
            return
        database = self._capsule_workspace / "state.sqlite3"
        if not database.is_file():
            QMessageBox.information(self, _("无法复核"), _("当前工作区没有运行数据库。"))
            return
        from ..core.state_query_service import resolve_review_item
        try:
            resolution = resolve_review_item(database, str(self._raw_record.get("record_id", "")), decision,
                                             actor="local-user", reason="manual review queue resolution")
        except (KeyError, ValueError) as exc:
            QMessageBox.information(self, _("无法处理待核"), str(exc))
            return
        updated = dict(self._raw_record)
        evidence = dict(updated.get("evidence") or {})
        review = dict(evidence.get("_review") or {})
        review["resolution"] = resolution
        evidence["_review"] = review
        updated["evidence"] = evidence
        self.show_record(updated)

    def _review_reprocess(self) -> None:
        from .reprocess_review import ReprocessReviewDialog
        if self._capsule_workspace is None or self._raw_record is None:
            return
        database = self._capsule_workspace / "state.sqlite3"
        if not database.is_file():
            QMessageBox.information(self, _("无法复核"), _("当前工作区没有运行数据库。"))
            return
        try:
            dialog = ReprocessReviewDialog(database, str(self._raw_record["record_id"]), self)
        except (ValueError, KeyError) as exc:
            QMessageBox.information(self, _("没有待确认候选"), str(exc))
            return
        try:
            if dialog.exec() and dialog.result_record is not None:
                self.show_record(dialog.result_record)
        finally:
            dialog.deleteLater()

    def show_item(self, item: ReviewItem) -> None:
        """从 ReviewItem 加载并展示。"""
        self._current_item = item
        self._raw_record = None
        self._requested_capsule_run = None
        self._cap_run_combo.setCurrentIndex(-1)
        self._reprocess_btn.setEnabled(False)
        self._confirm_review_btn.setEnabled(False)
        self._ignore_review_btn.setEnabled(False)
        self._render()

    def clear(self) -> None:
        """清空视图。"""
        self._current_item = None
        self._raw_record = None
        self._requested_capsule_run = None
        self._reprocess_btn.setEnabled(False)
        self._confirm_review_btn.setEnabled(False)
        self._ignore_review_btn.setEnabled(False)
        self._record_title.setText("")
        self._info_record_id.setText("")
        self._info_source.setText("")
        self._info_source.setToolTip("")
        self._info_fields_count.setText("")
        self._risk_badge.setText("")
        self._risk_badge.setStyleSheet("")
        self._risk_details.setText("")
        self._show_raw()
        self._evidence_text.clear()
        self._evidence_text.setPlaceholderText(_("选择一条记录以查看原始证据数据"))
        self._field_table.setRowCount(0)
        self._cap_run_combo.clear()
        self._cap_table.setRowCount(0)

    @Slot()
    def _show_raw(self) -> None:
        self._field_table.setCurrentCell(-1, -1)
        self._field_table.clearSelection()
        self._left_header.setText(_("原始证据"))
        self._raw_btn.setEnabled(False)
        if self._raw_record is not None:
            self._evidence_text.setPlainText(
                json.dumps(self._raw_record, ensure_ascii=False, indent=2, default=str)
            )

    @Slot(int, int, int, int)
    def _show_field_source(self, row: int, _column: int, _old_row: int, _old_column: int) -> None:
        item = self._current_item
        if item is None or self._raw_record is None or not 0 <= row < len(item.fields):
            return
        field = item.fields[row]
        trace = inspect_display_field(self._raw_record, field.name, field.value)
        self._left_header.setText(_("字段来源"))
        self._raw_btn.setEnabled(True)
        lines = [_("字段：{0}").format(field.name), _("证据级别：{0}").format(_trace_label(trace))]
        if trace.level != "missing":
            lines.append(_("当前值：{0}").format(json.dumps(field.value, ensure_ascii=False, default=str)))
        if self._capsule_workspace is None:
            lines.append(_("独立记录，未核实运行归属。"))
        if trace.level == "missing":
            lines.append(_("记录中没有此字段。"))
        elif trace.level == "conflict":
            lines.append(_("轨迹与本次记录、取值或质量检查不一致，不能据此确认当前值。"))
        elif trace.level == "row":
            lines.append(_("没有可绑定到当前字段的提取轨迹。"))
            if item.source_url:
                lines.append(_("记录来源：{0}").format(item.source_url))
        else:
            lines.extend([
                _("来源：{0}").format(trace.source),
                _("定位：{0}").format(trace.locator),
                _("命中：{0}").format(trace.matches),
                _("提取原值：{0}").format(json.dumps(trace.raw_value, ensure_ascii=False, default=str)),
            ])
            if trace.matches > 1:
                lines.append(_("此规则有多处命中，原值仅展示首个样本。"))
            if trace.level == "history":
                lines.append(_("提取时清洗值：{0}").format(json.dumps(trace.clean_value, ensure_ascii=False, default=str)))
                if trace.normalization:
                    lines.append(_("转换规则：{0}").format(trace.normalization))
                lines.append(_("这是转换前的历史来源，不是当前值的直接证明。"))
            lines.append(_("仅依据记录内的提取轨迹，未独立核验原始材料或来源身份。"))
        self._evidence_text.setPlainText(redact_log_text("\n".join(lines)))

    # ── 渲染 ───────────────────────────────────────────────────
    def _render(self) -> None:
        item = self._current_item
        if item is None:
            self.clear()
            return

        # 标题
        self._record_title.setText(_(f"记录: {item.record_id[:40]}{'...' if len(item.record_id) > 40 else ''}"))

        # 信息栏
        self._info_record_id.setText(f"ID: {item.record_id[:24]}...")
        self._info_source.setText(_(f"来源: {item.source_url[:60]}{'...' if len(item.source_url) > 60 else ''}"))
        self._info_source.setToolTip(item.source_url)
        self._info_fields_count.setText(_(f"字段: {len(item.fields)} 个"))

        # 风险评分
        risk = item.risk_score
        risk_color = _risk_color(risk)
        record_evidence = (self._raw_record or {}).get("evidence", {})
        quality = record_evidence.get("_quality", {}) if isinstance(record_evidence, dict) else {}
        quality = quality if isinstance(quality, dict) else {}
        assessment_unknown = self._raw_record is not None and not quality
        review_required = bool(quality.get("review_required"))
        if review_required or assessment_unknown:
            risk_color = QColor(ThemeManager.instance().tokens.warning)
        self._risk_badge.setText(_("待复核") if review_required else _("未评估") if assessment_unknown else f"{risk:.0f}")
        self._risk_badge.setStyleSheet(
            f"background-color: {risk_color.name()}; color: white; " +

            f"font-weight: 700; border-radius: {RADIUS['lg']}px; padding: 4px;"
        )

        risks_parts: list[str] = []
        if quality.get("missing_fields"):
            risks_parts.append(_(f"{len(quality['missing_fields'])}项配置字段待核对"))
        if item.missing_required:
            risks_parts.append(_(f"缺{len(item.missing_required)}项必填"))
        if item.rule_conflicts:
            risks_parts.append(_(f"{item.rule_conflicts}规则冲突"))
        if item.ai_conflicts:
            risks_parts.append(_(f"{item.ai_conflicts}AI冲突"))
        if item.structure_drift > 0.1:
            risks_parts.append(_("结构漂移"))
        if item.ocr_quality < 0.8:
            risks_parts.append(_("OCR质量低"))
        if item.duplicate:
            risks_parts.append(_("重复"))
        if review_required:
            risks_parts.insert(0, _("当前质量评估要求复核"))
        elif assessment_unknown:
            risks_parts.insert(0, _("未提供质量评估"))
        self._risk_details.setText(", ".join(risks_parts) if risks_parts else _("无风险"))

        # Never carry a previous row's field selection to a fresh record.
        self._show_raw()
        if self._raw_record is None:
            self._evidence_text.setPlainText(
                json.dumps({
                    "record_id": item.record_id,
                    "source_url": item.source_url,
                    "risk_score": risk,
                    "missing_required": item.missing_required,
                    "rule_conflicts": item.rule_conflicts,
                    "structure_drift": item.structure_drift,
                    "ocr_quality": item.ocr_quality,
                }, ensure_ascii=False, indent=2)
            )

        # 字段表格
        self._field_table.setRowCount(len(item.fields))
        data = self._raw_record.get("data") if self._raw_record is not None else None
        scalar_tooltips = {
            "null": _("值类型：空值（null）"),
            "boolean": _("值类型：布尔值"),
            "integer": _("值类型：整数"),
            "number": _("值类型：浮点数"),
            "empty-text": _("值类型：空文本"),
        }
        for row, field in enumerate(item.fields):
            # 字段名
            name_item = QTableWidgetItem(field.name)
            name_item.setToolTip(field.name)
            self._field_table.setItem(row, 0, name_item)

            # 值
            trace = inspect_display_field(self._raw_record, field.name, field.value) if self._raw_record is not None else None
            value_text = str(field.value) if field.value is not None else "null" if trace else "—"
            if trace and trace.level == "missing":
                value_text = _("未提取")
            value_item = QTableWidgetItem(value_text)
            kind = None
            if (
                trace is not None and trace.level not in ("missing", "conflict")
                and isinstance(data, dict) and field.name in data
            ):
                kind = scalar_tooltip_kind(field.value)
            value_item.setToolTip(scalar_tooltips.get(kind, value_text) if kind is not None else value_text)
            self._field_table.setItem(row, 1, value_item)

            # 来源
            origin_item = QTableWidgetItem(_trace_label(trace) if trace else _origin_label(field.origin))
            self._field_table.setItem(row, 2, origin_item)

            # 证据（截断）
            evidence = redact_log_text(trace.locator) if trace else field.evidence
            evidence_text = evidence[:200] + "..." if len(evidence) > 200 else evidence
            evidence_item = QTableWidgetItem(evidence_text or "—")
            if evidence:
                evidence_item.setToolTip(evidence)
            self._field_table.setItem(row, 3, evidence_item)

            # 置信度（带颜色）
            confidence = field.confidence if not trace or trace.level == "field" else None
            conf_text = _("未知") if confidence is None else f"{confidence:.0%}"
            conf_item = QTableWidgetItem(conf_text)
            if confidence is not None:
                conf_item.setForeground(_confidence_color(confidence))
            conf_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self._field_table.setItem(row, 4, conf_item)

    # ── 导出 ───────────────────────────────────────────────────
    @Slot()
    def _export_markdown(self) -> None:
        """导出当前记录证据为 Markdown 文件。"""
        if self._raw_record is None:
            QMessageBox.information(self, _("提示"), _("当前没有可导出的记录。"))
            return

        output_path, _selected_filter = QFileDialog.getSaveFileName(
            self, _("导出 Markdown"), f"record_{self._raw_record.get('record_id', 'evidence')}.md",
            _("Markdown 文件 (*.md)"),
        )
        if not output_path:
            return

        try:
            from pathlib import Path

            from omnicrawler.services.markdown_export import export_single_record_markdown

            export_single_record_markdown(
                self._raw_record,
                output_path=Path(output_path),
                style="card",
            )
            QMessageBox.information(self, _("导出成功"), _(f"已导出到: {output_path}"))
        except Exception as exc:
            QMessageBox.critical(self, _("导出失败"), str(exc))

    # ── 返回 ───────────────────────────────────────────────────
    @Slot()
    def _on_back(self) -> None:
        self.back_to_results.emit()


# 别名，保持向后兼容
ProfessionalReviewView = EvidenceView
