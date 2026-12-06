"""Independent, explicitly scoped quality drilldown for the results screen."""
from __future__ import annotations

from pathlib import Path
from threading import Event

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, Signal, Slot
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ...services.result_facets import STATUSES, FacetRecord, QualitySnapshot, load_quality_snapshot
from ..i18n import _

_PAGE_SIZE = 100


class _FacetSignals(QObject):
    completed = Signal(object, object)  # request identity, snapshot


class _FacetJob(QRunnable):
    """The job owns no widget and can safely finish after the dialog closes."""

    def __init__(self, database: Path, run_id: str, cancelled: Event) -> None:
        super().__init__()
        self.database = database
        self.run_id = run_id
        self.cancelled = cancelled
        self.signals = _FacetSignals()

    def run(self) -> None:
        try:
            result = load_quality_snapshot(self.database, self.run_id, cancelled=self.cancelled.is_set)
        except Exception:  # noqa: BLE001 - ensure worker failure becomes a terminal UI state
            result = QualitySnapshot(self.run_id, "database_error", None)
        if not self.cancelled.is_set():
            self.signals.completed.emit(self.cancelled, result)


class ResultFacetsDialog(QDialog):
    """Pick an explicit run and inspect one immutable snapshot; never infer it from a CSV."""

    def __init__(
        self, database: Path, parent: QWidget | None = None, *, run_id: str | None = None,
    ) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle(_("整次运行质量"))
        self.resize(720, 550)
        self._database = database
        self._active_request: Event | None = None
        self._snapshot: QualitySnapshot | None = None
        self._page = 0
        self._page_rows: tuple[FacetRecord, ...] = ()

        layout = QVBoxLayout(self)
        scope = QLabel(_("按工作区状态库中的运行 ID 统计，与当前 CSV 的内容、分页和筛选无关。"))
        scope.setWordWrap(True)
        layout.addWidget(scope)
        db_label = QLabel(str(database))
        db_label.setTextFormat(Qt.TextFormat.PlainText)
        db_label.setWordWrap(True)
        layout.addWidget(db_label)

        form = QHBoxLayout()
        run_label = QLabel(_("运行 ID"))
        self.run_edit = QLineEdit(run_id or "")
        self.run_edit.setAccessibleName(_("运行 ID"))
        run_label.setBuddy(self.run_edit)
        self.load_button = QPushButton(_("读取质量快照"))
        self.load_button.clicked.connect(self._start)
        self.cancel_button = QPushButton(_("取消读取"))
        self.cancel_button.setAutoDefault(False)
        self.cancel_button.setEnabled(False)
        self.cancel_button.clicked.connect(self._cancel_loading)
        self.run_edit.returnPressed.connect(self._start)
        form.addWidget(run_label)
        form.addWidget(self.run_edit)
        form.addWidget(self.load_button)
        form.addWidget(self.cancel_button)
        layout.addLayout(form)

        self.summary = QLabel()
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)

        navigation = QHBoxLayout()
        self.status_filter = QComboBox()
        self.status_filter.setAccessibleName(_("按质量状态筛选"))
        self.status_filter.addItem(_("全部状态"), None)
        self._status_labels = {"valid": _("通过"), "review": _("待复核"), "unassessed": _("未评估")}
        for status in STATUSES:
            self.status_filter.addItem(self._status_labels[status], status)
        self.status_filter.currentIndexChanged.connect(self._reset_page)
        self.previous_button = QPushButton(_("上一页"))
        self.previous_button.clicked.connect(self._previous_page)
        self.next_button = QPushButton(_("下一页"))
        self.next_button.clicked.connect(self._next_page)
        self.page_label = QLabel()
        for widget in (self.status_filter, self.previous_button, self.next_button, self.page_label):
            navigation.addWidget(widget)
        navigation.addStretch()
        layout.addLayout(navigation)

        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels([_("记录 ID"), _("记录类型"), _("质量状态")])
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.currentCellChanged.connect(self._show_record)
        layout.addWidget(self.table)
        self.preview = QPlainTextEdit()
        self.preview.setReadOnly(True)
        self.preview.setAccessibleName(_("所选记录的数据预览"))
        self.preview.setPlaceholderText(_("选择记录查看同一质量快照中的数据预览。"))
        layout.addWidget(self.preview)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.run_edit.textChanged.connect(self._reset_for_run)
        self.finished.connect(self._cancel_job)
        self._reset_for_run()

    @Slot()
    def _reset_for_run(self) -> None:
        self._snapshot = None
        self.summary.setText(_("未计算：请输入确切的运行 ID 并读取快照。"))
        self.load_button.setEnabled(self._active_request is None and bool(self.run_edit.text().strip()))
        self._reset_page()

    @Slot()
    def _start(self) -> None:
        run_id = self.run_edit.text().strip()
        if not run_id or self._active_request is not None:
            return
        self._reset_for_run()
        cancelled = Event()
        self._active_request = cancelled
        self._set_loading(True)
        self.summary.setText(_("正在读取运行 {0} 的质量快照…").format(run_id))
        # A parent can be destroyed without triggering dialog.finished. Keep cancellation
        # independent of the deleted widget and never wait for SQLite on the UI thread.
        self.destroyed.connect(cancelled.set)
        job = _FacetJob(self._database, run_id, cancelled)
        job.signals.completed.connect(self._show_snapshot, Qt.ConnectionType.QueuedConnection)
        QThreadPool.globalInstance().start(job)

    def _set_loading(self, loading: bool) -> None:
        self.run_edit.setEnabled(not loading)
        self.load_button.setEnabled(not loading and bool(self.run_edit.text().strip()))
        self.cancel_button.setEnabled(loading)

    def _retire_request(self) -> Event | None:
        request = self._active_request
        if request is not None:
            self._active_request = None
            self.destroyed.disconnect(request.set)
        return request

    @Slot(object, object)
    def _show_snapshot(self, request: Event, snapshot: QualitySnapshot) -> None:
        # Even a queued completion for the very same run ID can belong to
        # a cancelled request. Retire only the request that produced this one.
        if request is not self._active_request:
            return
        self._retire_request()
        self._set_loading(False)

        if snapshot.run_id != self.run_edit.text().strip():
            self.summary.setText(_("未计算：返回的运行 ID 与请求不一致。"))
            return
        counts = snapshot.counts
        if counts is None:
            reasons = {
                "no_run": _("状态库中没有此运行 ID"),
                "row_budget": _("记录数超过统计上限"),
                "byte_budget": _("记录内容超过统计上限"),
                "invalid_data": _("记录缺少 ID，无法生成完整快照"),
                "cancelled": _("已取消"),
                "database_error": _("无法读取工作区状态库"),
            }
            self.summary.setText(
                _("未计算（运行 {0}）：{1}。").format(
                    snapshot.run_id, reasons.get(snapshot.reason or "", _("没有可用的完整运行快照")),
                )
            )
            return
        self._snapshot = snapshot
        self.summary.setText(
            _("运行 {0}：共 {1} 条｜通过 {2}｜待复核 {3}｜未评估 {4}").format(
                snapshot.run_id, sum(counts.values()), *(counts[status] for status in STATUSES),
            )
        )
        self._reset_page()

    @Slot()
    def _cancel_loading(self) -> None:
        if self._active_request is None:
            return
        self._cancel_job()
        self._set_loading(False)
        self.summary.setText(_("未计算：已取消读取。可重新选择运行 ID。"))
        self.run_edit.setFocus()

    @Slot()
    def _cancel_job(self) -> None:
        request = self._retire_request()
        if request is not None:
            request.set()

    @Slot()
    def _reset_page(self) -> None:
        self._page = 0
        self._show_page()

    @Slot()
    def _previous_page(self) -> None:
        self._page -= 1
        self._show_page()

    @Slot()
    def _next_page(self) -> None:
        self._page += 1
        self._show_page()

    def _show_page(self) -> None:
        snapshot = self._snapshot
        status = self.status_filter.currentData()
        counts = snapshot.counts if snapshot is not None else None
        total = 0 if counts is None else sum(counts.values()) if status is None else counts[status]
        pages = (total + _PAGE_SIZE - 1) // _PAGE_SIZE
        self._page = max(0, min(self._page, pages - 1))
        self._page_rows = (
            snapshot.select(status, offset=self._page * _PAGE_SIZE, limit=_PAGE_SIZE)
            if snapshot is not None else ()
        )
        self.status_filter.setEnabled(counts is not None)
        self.previous_button.setEnabled(self._page > 0)
        self.next_button.setEnabled(self._page + 1 < pages)
        self.page_label.setText(
            _("第 {0} / {1} 页（{2} 条）").format(self._page + 1, pages, total)
            if pages else (_("此状态没有记录") if counts is not None else "")
        )

        self.table.clearContents()
        self.table.setRowCount(len(self._page_rows))
        self.table.setCurrentCell(-1, -1)
        self.preview.clear()
        for index, record in enumerate(self._page_rows):
            for column, text in enumerate((record.record_id, record.record_type, self._status_labels[record.status])):
                self.table.setItem(index, column, QTableWidgetItem(text[:512]))

    @Slot(int, int, int, int)
    def _show_record(self, row: int, _column: int, _previous_row: int, _previous_column: int) -> None:
        if 0 <= row < len(self._page_rows):
            data = self._page_rows[row].data_json
            self.preview.setPlainText(data[:4000] + (_("\n…（预览已截断）") if len(data) > 4000 else ""))
        else:
            self.preview.clear()
