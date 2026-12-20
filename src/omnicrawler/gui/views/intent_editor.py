"""Explicit four-intent review editor for an immutable formal delivery."""
from __future__ import annotations

import csv
import hashlib
import json
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ...review.edit_intents import StaleReviewError
from ..core.state_query_service import commit_review_intent
from ..i18n import _


class IntentEditor(QDialog):
    """Apply one explicit user intent without mutating the frozen delivery."""

    effective_ready = Signal(str)

    def __init__(self, parent: QWidget | None, path: Path, record_id: str, field: str,
                 value: str, scope: str = "", scope_field: str = "scope",
                 base_value: str | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(_("选择更正方式"))
        self.setWindowModality(Qt.WindowModality.WindowModal)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.resize(520, 300)
        self.path = path.resolve()
        self.record_id = record_id
        self.field = field
        # `value` is what the effective view displays; `base_value` is the
        # immutable source CSV value checked against the state store.
        self.original = value if base_value is None else base_value
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(_("记录 {0} · 字段 {1}").format(record_id, field), self))
        form = QFormLayout()
        self.intent = QComboBox(self)
        self.intent.setAccessibleName(_("更正意图"))
        for label, key in ((_("仅改这一格"), "cell"), (_("批量改本版匹配项"), "batch"),
                           (_("仅存候选规则"), "candidate"), (_("教长期规则"), "rule")):
            self.intent.addItem(label, key)
        self.value = QLineEdit(self)
        self.value.setAccessibleName(_("新值"))
        self.value.setText("" if value is None else str(value))
        self.scope_field = QLineEdit(self)
        self.scope_field.setAccessibleName(_("范围字段"))
        self.scope_field.setText(scope_field)
        self.scope = QLineEdit(self)
        self.scope.setAccessibleName(_("范围值"))
        self.scope.setText(scope)
        self.reason = QLineEdit(self)
        self.reason.setAccessibleName(_("更正理由"))
        self.reason.setPlaceholderText(_("可选：为什么这样更正"))
        self._saving = False
        self.base_version = self._current_delivery_version()
        for label, widget in ((_("意图"), self.intent), (_("新值"), self.value),
                              (_("范围字段"), self.scope_field), (_("范围值"), self.scope),
                              (_("理由"), self.reason)):
            form.addRow(label, widget)
        layout.addLayout(form)
        self.status = QLabel(_("原交付不会被改写；有效结果另存。"), self)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        row = QHBoxLayout()
        row.addStretch()
        cancel = QPushButton(_("取消"), self)
        cancel.clicked.connect(self.reject)
        self.save = QPushButton(_("保存覆盖层"), self)
        self.save.setDefault(True)
        self.save.clicked.connect(self._save)
        row.addWidget(cancel)
        row.addWidget(self.save)
        layout.addLayout(row)
        self.intent.currentIndexChanged.connect(self._sync)
        self._sync()

    def _sync(self) -> None:
        needs_scope = self.intent.currentData() in {"batch", "candidate", "rule"}
        self.scope_field.setEnabled(needs_scope)
        self.scope.setEnabled(needs_scope)

    def _rows(self) -> tuple[list[str], list[dict[str, str]]]:
        with self.path.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream)
            headers = list(reader.fieldnames or [])
            rows = list(reader)
        if "record_id" not in headers:
            raise ValueError(_("正式交付缺少 record_id"))
        return headers, rows

    def _version(self, snapshot: object) -> str:
        digest = hashlib.sha256()
        for name in ("records.csv", "records.jsonl", "responses.csv"):
            candidate = self.path.with_name(name)
            if candidate.is_file():
                digest.update(name.encode("utf-8"))
                digest.update(candidate.read_bytes())
        digest.update(json.dumps(snapshot, sort_keys=True, ensure_ascii=False).encode("utf-8"))
        return digest.hexdigest()[:24]

    def _current_delivery_version(self) -> str:
        try:
            headers, rows = self._rows()
        except OSError:
            return ""
        return self._version({"headers": headers, "rows": rows})

    def _save(self) -> None:
        if self._saving:
            return
        self._saving = True
        self.save.setEnabled(False)
        try:
            if self.path.name != "records.csv" or self.path.parent.name != "output":
                raise ValueError(_("只能从正式 output/records.csv 发起更正"))
            row = next((item for item in self._rows()[1] if item.get("record_id") == self.record_id), None)
            if row is None:
                raise StaleReviewError(_("当前正式交付中已没有所选记录"))
            if str(row.get(self.field, "")) != self.original:
                raise StaleReviewError(_("所选值已变化，旧建议不能覆盖新稿"))
            kind = str(self.intent.currentData())
            scope_field = self.scope_field.text().strip() or "scope"
            scope_value = self.scope.text().strip()
            headers, rows = self._rows()
            if kind in {"batch", "rule"} and not scope_value:
                raise ValueError(_("请填写本版匹配范围值"))
            snapshot = {"headers": headers, "rows": rows}
            version = self._version(snapshot)
            if version != self.base_version:
                raise StaleReviewError(_("项目已切换到新版本，迟到的建议不能提交"))
            result = commit_review_intent(self.path.parent.parent / "state.sqlite3",
                                          source=self.path, project=str(self.path),
                                          headers=headers, rows=rows, version=version,
                                          record_id=self.record_id, field=self.field,
                                          original=self.original, kind=kind, value=self.value.text(),
                                          scope_field=scope_field, scope_value=scope_value,
                                          reason=self.reason.text().strip())
            target = Path(str(result["target"]))
            self.status.setText(_("已保存并重放：{0}；原交付未改。").format(target.name))
            self.effective_ready.emit(str(target))
            self.accept()
        except (OSError, ValueError, KeyError) as exc:
            self.status.setText(str(exc))
            self._saving = False
            self.save.setEnabled(True)
        except Exception as exc:  # Qt slot must keep the error visible to the user
            self.status.setText(f"{type(exc).__name__}: {exc}")
            self._saving = False
            self.save.setEnabled(True)
