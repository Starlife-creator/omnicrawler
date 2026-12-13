"""A bounded, read-only working view, never a delivery or an editing surface."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from threading import Event

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, QTimer, Signal, Slot
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QDialogButtonBox,
    QLabel,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ...services.result_working_changes import WorkingPreview, read_working_preview
from ..core.run_states import is_terminal
from ..i18n import _


class _Signals(QObject):
    ready = Signal(object)


class _ReadPreview(QRunnable):
    def __init__(self, database: Path, run_id: str, closed: Event) -> None:
        super().__init__()
        self.database, self.run_id, self.closed = database, run_id, closed
        self.signals = _Signals()

    def run(self) -> None:
        try:
            result = read_working_preview(self.database, self.run_id)
        except (OSError, ValueError, sqlite3.Error):
            result = None
        if not self.closed.is_set():
            self.signals.ready.emit(result)


class WorkingRecordsDialog(QDialog):
    """Pinned to one run; don't fall back to the most recent workspace result."""

    def __init__(self, database: Path, run_id: str, parent: QWidget) -> None:
        super().__init__(parent)
        self.setWindowTitle(_("本次工作记录（未封存）"))
        self.setAccessibleName(_("本次工作记录（未封存）"))
        self.resize(840, 520)
        self._database, self._run_id = database, run_id
        self._closed = Event()
        self._busy = False
        self._head: int | None = None
        layout = QVBoxLayout(self)
        self._status = QLabel(_("运行 {0}，仅显示最近变更，不是正式交付。").format(run_id))
        self._status.setWordWrap(True)
        self._status.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self._status)
        self._table = QTableWidget(0, 3, self)
        self._table.setHorizontalHeaderLabels([_("记录 ID"), _("类型"), _("当前暂存内容")])
        self._table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._table.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(self._table)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._refresh)
        self.finished.connect(self._stop)
        self._timer.start()
        self._refresh()

    @Slot()
    def _refresh(self) -> None:
        if self._busy or self._closed.is_set():
            return
        self._busy = True
        job = _ReadPreview(self._database, self._run_id, self._closed)
        job.signals.ready.connect(self._accept)
        QThreadPool.globalInstance().start(job)

    @Slot(object)
    def _accept(self, preview: WorkingPreview | None) -> None:
        self._busy = False
        if self._closed.is_set():
            return
        if preview is None:
            self._status.setText(_("当前工作记录暂不可读；不会回退到其他任务。"))
            return
        self._status.setText(_("运行 {0} · {1} · 最近变更 {2}；仅暂存，不是正式交付。").format(
            self._run_id, preview.run_status, preview.head,
        ))
        if self._head != preview.head:
            self._head = preview.head
            self._table.setRowCount(len(preview.rows))
            for row, (record_id, kind, data) in enumerate(preview.rows):
                for column, text in enumerate((record_id, kind, data if data is not None else _("内容超过预览限额"))):
                    self._table.setItem(row, column, QTableWidgetItem(text))
        if is_terminal(preview.run_status):
            self._timer.stop()

    @Slot(int)
    def _stop(self, _result: int) -> None:
        self._closed.set()
        self._timer.stop()
