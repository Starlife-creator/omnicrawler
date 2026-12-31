"""Teach one missing field and approve an immutable reviewed copy."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ...services.guided_repair import Lesson, Plan, merge, preview, withdraw_teaching
from ..core.background_worker import BackgroundWorker
from ..core.worker_owned_widget import WorkerOwnedWidget
from ..i18n import _


class _ReviewWorker(BackgroundWorker):
    def __init__(self, parent: QWidget, lesson: Lesson, plan: Plan | None, selected: set[str],
                 teach: bool = False):
        super().__init__(parent)
        self.lesson, self.plan, self.selected, self.teach = lesson, plan, selected, teach

    def work(self) -> Path | Plan:
        if self.plan is None:
            return preview(self.lesson, self.isInterruptionRequested)
        return merge(self.plan, self.selected, self.isInterruptionRequested, teach=self.teach)


class GuidedRepair(WorkerOwnedWidget):
    published = Signal(object)

    def __init__(self, parent: QWidget, lesson: Lesson, context: str):
        super().__init__(parent)
        self.setWindowFlag(Qt.WindowType.Window)
        self.setWindowModality(Qt.WindowModality.WindowModal)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle(_("从一个示例补采空值"))
        self.setAccessibleName(self.windowTitle())
        self.resize(840, 580)
        self.lesson = lesson
        self.plan: Plan | None = None
        self.worker: _ReviewWorker | None = None
        layout = QVBoxLayout(self)
        heading = QLabel(_("补采「{}」 · 只读取本地网页存档").format(lesson.field))
        heading.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(heading)
        sample = QPlainTextEdit()
        sample.setAccessibleName(_("示例记录"))
        sample.setReadOnly(True)
        sample.setPlainText(context[:4000])
        sample.setMaximumHeight(100)
        layout.addWidget(sample)
        actions = QHBoxLayout()
        self.answer = QLineEdit()
        self.answer.setPlaceholderText(_("输入该条记录在原网页上的正确值"))
        self.answer.setAccessibleName(_("示例正确值"))
        self.answer.setMaxLength(512)
        self.answer.textChanged.connect(self._reset)
        self.try_rule = QPushButton(_("预览同类缺失行"))
        self.try_rule.clicked.connect(self._preview)
        self.answer.returnPressed.connect(self.try_rule.click)
        self.reuse = QPushButton(_("复用上次规则…"))
        self.reuse.clicked.connect(self._reuse)
        self.withdraw = QPushButton(_("撤回已保存教学规则…"))
        self.withdraw.clicked.connect(self._withdraw)
        for widget in (self.answer, self.try_rule, self.reuse, self.withdraw):
            actions.addWidget(widget)
        layout.addLayout(actions)
        self.status = QLabel()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.grid = QTableWidget(0, 3)
        self.grid.setAccessibleName(_("补采候选"))
        self.grid.setHorizontalHeaderLabels([_("合并"), _("候选值"), _("原始网页")])
        self.grid.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.grid.setAlternatingRowColors(True)
        header = self.grid.horizontalHeader()
        assert header is not None
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.grid.itemChanged.connect(self._counts)
        layout.addWidget(self.grid, 1)
        note = QLabel(_("工作区 reviews 下保存复核版 CSV 和 review.json。只有勾选同意，规则才可用于以后复用；撤回后保留人工复核版，原交付不变。复制或迁移新规则后须重新确认教学。"))
        note.setWordWrap(True)
        layout.addWidget(note)
        self.consent = QCheckBox(_("同意将本次修正保存为以后可复用的规则"))
        self.consent.setToolTip(_("不勾选只生成本次复核版；未来规则复用必须明确同意。"))
        layout.addWidget(self.consent)
        bottom = QHBoxLayout()
        self.count = QLabel()
        bottom.addWidget(self.count)
        bottom.addStretch()
        cancel = QPushButton(_("取消"))
        cancel.clicked.connect(self.close)
        bottom.addWidget(cancel)
        self.apply = QPushButton(_("合并勾选项并查看"))
        self.apply.clicked.connect(self._merge)
        bottom.addWidget(self.apply)
        layout.addLayout(bottom)
        self._reset()

    def _reset(self) -> None:
        self.plan = None
        self.grid.setRowCount(0)
        self.status.setText(_("每次检查前 200 条缺失和当前示例，最多对照 20 条非空记录。仅处理同站、单条目网页。"))
        self._counts()

    def _selected(self) -> set[str]:
        if self.plan is None:
            return set()
        return {c.record_id for i, c in enumerate(self.plan.changes)
                if (item := self.grid.item(i, 0)) is not None and item.checkState() == Qt.CheckState.Checked}

    def _counts(self) -> None:
        n = len(self._selected())
        self.apply.setEnabled(bool(n) and self.worker is None)
        if self.plan:
            text = _("合并后本列空值预计从 {0} 降至 {1}").format(self.plan.missing, self.plan.missing - n)
            if self.plan.unresolved:
                text += _("；本批 {0} 条无可靠归档，需人工必查").format(len(self.plan.unresolved))
            self.count.setText(text)
        else:
            self.count.setText("")

    def approved_evidence(self) -> dict[str, tuple[str, str, str]]:
        """Keep the approved source distinct from the unmodified extraction log."""
        assert self.plan is not None
        selected = self._selected()
        rule = self.plan.rule
        selector = rule.tag + ("." + rule.css_class if rule.css_class else "")
        result = {}
        for change in self.plan.changes:
            if change.record_id in selected:
                text = _("本地补采 · {0}\n原值为空，提取值为 {1}\n规则 {2}\n来源 {3}\n网页 SHA-256 {4}\n原运行 {5}").format(
                    rule.field, change.value, selector, change.url, change.sha256, self.lesson.owner)
                result[change.record_id] = (change.url, change.value, text)
        return result

    def _preview(self) -> None:
        self._reset()
        self._start(replace(self.lesson, answer=self.answer.text()))

    def _withdraw(self) -> None:
        path, __ = QFileDialog.getOpenFileName(self, _("选择要撤回的教学规则"),
                                               str(self.lesson.path.parent.parent / "reviews"),
                                               "review.json (review.json)")
        if not path:
            return
        try:
            marker = withdraw_teaching(Path(path))
        except (OSError, ValueError) as exc:
            self.status.setText(str(exc))
            return
        self.status.setText(_("已撤回教学规则：{0}。原人工复核版保留，该规则不能再复用。").format(marker.parent.name))

    def _reuse(self) -> None:
        path, __ = QFileDialog.getOpenFileName(self, _("选择已确认的 review.json"),
                                               str(self.lesson.path.parent.parent / "reviews"), "review.json (review.json)")
        if path:
            self.answer.clear()
            self._reset()
            self._start(replace(self.lesson, rule_file=Path(path)))

    def _merge(self) -> None:
        if self.plan and self._selected():
            self._start(self.plan.lesson, self.plan)

    def _start(self, lesson: Lesson, plan: Plan | None = None) -> None:
        if self.worker or self._worker_shutdown_requested:
            return
        worker = _ReviewWorker(self, lesson, plan, self._selected(), self.consent.isChecked())
        self.worker = worker
        self._busy(True)
        self.status.setText(_("正在复核原始交付和网页存档…"))
        worker.succeeded.connect(self._done)
        worker.failed.connect(self._failed)
        worker.finished.connect(self._finished)
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _busy(self, busy: bool) -> None:
        for widget in (self.answer, self.try_rule, self.reuse, self.withdraw, self.consent, self.grid):
            widget.setEnabled(not busy)
        self._counts()

    def _finished(self) -> None:
        self.worker = None
        self._busy(False)

    def _failed(self, reason: str) -> None:
        self._reset()
        self.status.setText(reason)

    def _done(self, result: object) -> None:
        if self._worker_shutdown_requested:
            return
        if isinstance(result, Path):
            self.published.emit(result)
            self.close()
            return
        assert isinstance(result, Plan)
        rule = result.rule
        selector = rule.tag + ("." + rule.css_class if rule.css_class else "")
        self.status.setText(_("规则 {0} · 命中 {1} 行 · 与 {2} 条非空值一致。请逐条核对，未勾选的不变。").format(
            selector, len(result.changes), result.controls))
        self.grid.setRowCount(len(result.changes))
        for i, change in enumerate(result.changes):
            item = QTableWidgetItem()
            item.setCheckState(Qt.CheckState.Checked if change.record_id == self.lesson.example
                               and self.answer.text() else Qt.CheckState.Unchecked)
            self.grid.setItem(i, 0, item)
            for col, text in enumerate((change.value, change.url), 1):
                cell = QTableWidgetItem(text)
                cell.setToolTip(text)
                self.grid.setItem(i, col, cell)
        self.plan = result
        self._counts()
