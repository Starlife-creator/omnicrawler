"""Visible dual-version XML review workbench for K18."""
from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..core.state_query_service import commit_xml_review_intent, export_xml_review, xml_review_snapshot
from ..i18n import _


class XmlReviewDialog(QDialog):
    """Review two XML versions, four intents, states and revocation."""

    def __init__(self, parent: QWidget | None, db_path: Path, old_path: Path,
                 new_path: Path) -> None:
        super().__init__(parent)
        self.setWindowTitle(_("XML 双版本复核工作台"))
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.resize(900, 620)
        self.db_path, self.old_path, self.new_path = db_path, old_path, new_path
        layout = QVBoxLayout(self)
        self.heading = QLabel(self)
        self.heading.setWordWrap(True)
        layout.addWidget(self.heading)
        self.table = QTableWidget(0, 5, self)
        self.table.setAccessibleName(_("XML 复核单元"))
        self.table.setHorizontalHeaderLabels([_("记录"), _("字段"), _("当前值"), _("状态"), _("变化")])
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        layout.addWidget(self.table, 1)
        row = QHBoxLayout()
        self.intent = QComboBox(self)
        self.intent.setAccessibleName(_("XML 更正意图"))
        for label, key in ((_("仅改这一格"), "cell"), (_("批量改已选行"), "batch"),
                           (_("仅存候选规则"), "candidate"), (_("教长期规则"), "rule")):
            self.intent.addItem(label, key)
        self.value = QLineEdit(self)
        self.value.setAccessibleName(_("XML 新值"))
        self.apply = QPushButton(_("应用意图"), self)
        self.apply.clicked.connect(self._apply)
        for widget in (self.intent, self.value, self.apply):
            row.addWidget(widget)
        layout.addLayout(row)
        revoke_row = QHBoxLayout()
        self.revocable = QComboBox(self)
        self.revocable.setAccessibleName(_("可撤回操作"))
        self.revoke = QPushButton(_("撤回所选操作"), self)
        self.revoke.clicked.connect(self._revoke)
        revoke_row.addWidget(self.revocable, 1)
        revoke_row.addWidget(self.revoke)
        self.export = QPushButton(_("导出有效 XML…"), self)
        self.export.clicked.connect(self._export)
        revoke_row.addWidget(self.export)
        layout.addLayout(revoke_row)
        self._last_submission: tuple[object, ...] | None = None
        self.value.textChanged.connect(self._invalidate_submission)
        self.table.currentCellChanged.connect(self._invalidate_submission)
        self.status = QLabel(self)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        close = QPushButton(_("关闭"), self)
        close.clicked.connect(self.accept)
        layout.addWidget(close, 0, Qt.AlignmentFlag.AlignRight)
        self.reload()

    def _set_snapshot(self, snapshot: dict[str, Any]) -> None:
        cells = list(snapshot["cells"])
        self.table.setRowCount(len(cells))
        for index, cell in enumerate(cells):
            values = (str(cell["record_id"]), str(cell["field"]), str(cell["value"]),
                      str(cell["state"]), _("是") if cell["changed"] or cell["withdrawn"] else _("否"))
            for column, text in enumerate(values):
                self.table.setItem(index, column, QTableWidgetItem(text))
        self.table.resizeColumnsToContents()
        self.heading.setText(_("项目 {0} · 旧版 {1} → 新版 {2} · 变更字段 {3} · 撤回记录 {4}").format(
            snapshot["project"], snapshot["old_version"], snapshot["new_version"],
            len(snapshot["changed"]), len(snapshot["withdrawn"])))
        self.revocable.clear()
        for item in snapshot["revisable"]:
            text = " · ".join(str(item[key]) for key in ("kind", "field", "value"))
            self.revocable.addItem(text, item["event_id"])
        self.revoke.setEnabled(self.revocable.count() > 0)

    def reload(self) -> None:
        self._last_submission = None
        try:
            self._set_snapshot(xml_review_snapshot(self.db_path, self.old_path, self.new_path))
        except Exception as exc:
            self.status.setText(f"{type(exc).__name__}: {exc}")

    def _selected_record(self) -> str | None:
        row = self.table.currentRow()
        if row < 0:
            return None
        item = self.table.item(row, 0)
        return item.text() if item is not None else None

    def _invalidate_submission(self, *_args: object) -> None:
        self._last_submission = None

    def _apply(self) -> None:
        record_id = self._selected_record()
        if record_id is None or not self.value.text():
            self.status.setText(_("请选择一行并填写新值"))
            return
        field_item = self.table.item(self.table.currentRow(), 2)
        field = self.table.item(self.table.currentRow(), 1)
        if field_item is None or field is None:
            return
        # The third column is current value; the second column is field name.
        kind = str(self.intent.currentData())
        selected: set[str] = set()
        for model_index in self.table.selectedIndexes():
            cell = self.table.item(model_index.row(), 0)
            if cell is not None:
                selected.add(cell.text())
        selected_rows = sorted(selected)
        targets = tuple(selected_rows) if kind == "batch" else ()
        submission = (kind, record_id, field.text(), self.value.text(), targets)
        if submission == self._last_submission:
            self.status.setText(_("重复点击已忽略"))
            return
        try:
            snapshot = commit_xml_review_intent(self.db_path, self.old_path, self.new_path,
                                                action="propose", kind=kind, record_id=record_id,
                                                field=field.text(), value=self.value.text(), targets=targets,
                                                reason="explicit review intent")
            self._set_snapshot(snapshot)
            self._last_submission = submission
            self.status.setText(_("已应用 {0}；封存 XML 原件未改").format(kind))
        except Exception as exc:
            self._last_submission = None
            self.status.setText(f"{type(exc).__name__}: {exc}")

    def _export(self) -> None:
        target, _selected = QFileDialog.getSaveFileName(
            self, _("导出有效 XML"), str(self.new_path.with_name("effective.xml")), "XML (*.xml)")
        if not target:
            return
        try:
            result = export_xml_review(self.db_path, self.old_path, self.new_path, Path(target))
            self.status.setText(_("已导出有效 XML：{0}（原件未改）").format(result["target"]))
        except Exception as exc:
            self.status.setText(f"{type(exc).__name__}: {exc}")

    def _revoke(self) -> None:
        target = self.revocable.currentData()
        if not target:
            return
        try:
            snapshot = commit_xml_review_intent(self.db_path, self.old_path, self.new_path,
                                                action="revoke", target_op=str(target),
                                                event_id="gui-revoke:" + uuid.uuid4().hex)
            self._last_submission = None
            self._set_snapshot(snapshot)
            self.status.setText(_("已追加撤回事件；人工值和其他操作保持"))
        except Exception as exc:
            self.status.setText(f"{type(exc).__name__}: {exc}")
