"""结果表格视图。

QTableView + 流式 CSV Model，支持分页、排序、Excel 导出。
CSV 索引（行计数）与 JSONL 证据查找均通过后台线程执行，避免大文件阻塞 UI。
"""

from __future__ import annotations

import csv
import io
import json
import logging
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

from PySide6.QtCore import (
    QAbstractTableModel,
    QEasingCurve,
    QModelIndex,
    QPersistentModelIndex,
    QPoint,
    QPropertyAnimation,
    QRegularExpression,
    QSortFilterProxyModel,
    Qt,
    QThread,
    Signal,
)
from PySide6.QtGui import QAction, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFileDialog,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QProgressDialog,
    QPushButton,
    QSpinBox,
    QSplitter,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from ...core.utils import excel_safe
from ...services.guided_repair import Lesson
from ..core.csv_review import CsvGaps, GapExportWorker
from ..core.worker_owned_widget import WorkerOwnedWidget
from ..core.workers import ROWS_PER_PAGE, CsvIndexWorker, JsonlSearchWorker, RecordSearchWorker
from ..design_system import repolish_widget
from ..i18n import _
from .guided_repair import GuidedRepair
from .intent_editor import IntentEditor
from .result_facets_dialog import ResultFacetsDialog

#: 证据缓存上限。每条是一整条记录的证据 JSON（含字段来源与质量分），
#: 而 `record_id` 带 run_id ⇒ 每跑一次任务就全换一批。 256 条足够覆盖
#: 「当前页反复点几条」的实际用法，同时把长时间浏览的增长封住。
_EVIDENCE_CACHE_MAX = 256

# ★ 2026-12-01：`ROWS_PER_PAGE` 原先在这里和 `gui/core/workers.py` **各定义一次**
# （都是 1000），靠一行注释「保持一致」约束。这类"两个常量 + 一句注释"的写法
# 正是最容易腐化的形态：改了一处、忘了另一处，分页宽度与索引步长从此不一致，
# 而且**不会报错** —— 索引按 1000 建、展示按 1200 翻页，越界或空页随机出现。
# 现在只保留 `core/workers.py` 一处定义（那里是索引侧，本来就该是下限层），
# 这里改为导入，两边天然同源。

_logger = logging.getLogger(__name__)


class CsvStreamModel(QAbstractTableModel):
    """流式 CSV 数据模型。

    按需加载 CSV 行，避免启动时扫描全文。
    表头与行计数通过 CsvIndexWorker 异步获取，避免大文件阻塞 UI。
    """

    indexing_started = Signal()
    first_page_ready = Signal()
    indexing_finished = Signal(int)  # total_rows
    indexing_failed = Signal(str)
    indexing_cancelled = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._filepath: Path | None = None
        self._headers: list[str] = []
        self._rows: list[list[str]] = []
        self._total_rows: int = 0
        self._file_size: int = 0
        self._avg_line_size: int = 200  # 估计平均行长
        self._line_offsets: list[int] = []
        #: 每页起始**字节偏移**（后台索引线程建；空列表表示不可用，回退逐行跳过）
        self._byte_offsets: list[int] = []
        self._index_worker: CsvIndexWorker | None = None
        self.gaps: CsvGaps | None = None
        self.gap_key: int | None = None
        self.last_error: str | None = None  # A17：最近一次翻页/加载错误（视图层展示）

    def load_file_async(self, filepath: Path) -> bool:
        """异步加载 CSV 文件。

        立即返回 True 表示已派发索引任务。
        first_page_ready 先发布可用首页；完整分页索引完成后再通知总行数。
        """
        self.clear()
        self._filepath = filepath
        self.indexing_started.emit()

        self._index_worker = CsvIndexWorker(filepath, parent=self)
        self._index_worker.first_page_ready.connect(self._on_first_page)
        self._index_worker.finished_indexing.connect(self._on_indexed)
        self._index_worker.failed.connect(self._on_index_failed)
        self._index_worker.interrupted.connect(self._on_index_worker_interrupted)
        self._index_worker.finished.connect(self._on_index_worker_finished)
        self._index_worker.finished.connect(self._index_worker.deleteLater)
        self._index_worker.start()
        return True

    def clear(self) -> None:
        # A finished thread may already have queued a result on the GUI thread.
        if self._index_worker is not None:
            self._index_worker.requestInterruption()
            self._index_worker = None
        self.beginResetModel()
        self._filepath = None
        self.gaps = None
        self.gap_key = None
        self._rows = []
        self._headers = []
        self._line_offsets = []
        self._byte_offsets = []
        self._file_size = self._total_rows = 0
        self.last_error = None
        self.endResetModel()

    def _accept_index_data(self) -> bool:
        worker = self._index_worker
        if worker is None or self.sender() is not worker:
            return False
        if worker.isInterruptionRequested():
            self._on_index_worker_interrupted()
            return False
        return True

    def _on_first_page(self, headers: list[str], rows: list[list[str]]) -> None:
        if not self._accept_index_data():
            return
        self.beginResetModel()
        self._headers = headers
        self._rows = rows
        self.endResetModel()
        self.first_page_ready.emit()

    def _on_indexed(
        self, _headers: list, total_rows: int, file_size: float, offsets: list[int]
    ) -> None:
        """Publish only the verified totals; keep the displayed page and selection."""
        if not self._accept_index_data():
            return
        self._total_rows = total_rows
        self.gaps = getattr(self._index_worker, "gaps", None)
        self._file_size = int(file_size)
        # ★ 2026-11-25：`offsets` 是**字节偏移**（由 CsvIndexWorker 在后台线程建好）。
        # 有了它 `_load_page` 可以直接 seek，不再从文件头逐行跳过。
        self._byte_offsets = offsets
        self._line_offsets = list(range(0, total_rows, ROWS_PER_PAGE)) or [0]
        self.indexing_finished.emit(total_rows)

    def _on_index_failed(self, message: str) -> None:
        """索引失败回调（主线程）。"""
        if self._index_worker is not None and self.sender() is self._index_worker:
            self.clear()
            self.indexing_failed.emit(message)

    def _on_index_worker_interrupted(self) -> None:
        """索引任务被取消（主线程）。仅当前任务有效。"""
        if self._index_worker is None or self.sender() is not self._index_worker:
            return  # 旧任务迟到的取消信号，已被新任务取代
        self.clear()
        self.indexing_cancelled.emit()

    def _on_index_worker_finished(self) -> None:
        """线程结束后清理引用。"""
        sender = self.sender()
        if sender is self._index_worker:
            self._index_worker = None

    def load_file(self, filepath: Path) -> bool:
        """同步加载 CSV 文件（仅读表头和建立偏移索引）。

        保留同步入口以兼容已有调用；新代码应优先使用 load_file_async。
        """
        self.clear()  # A queued asynchronous result must not replace this synchronous load.
        self.beginResetModel()
        try:
            self._filepath = filepath
            self._file_size = filepath.stat().st_size
            self._rows = []
            self._line_offsets = []
            self._byte_offsets = []

            from ..core.csv_page_index import index_csv_pages

            if self._file_size == 0:
                self.endResetModel()
                return False
            self._headers, self._total_rows, self._byte_offsets = index_csv_pages(
                filepath, rows_per_page=ROWS_PER_PAGE,
            )
            self._line_offsets = list(range(0, self._total_rows, ROWS_PER_PAGE)) or [0]

            self._load_page(0)
            self.endResetModel()
            return True
        except Exception:
            self.endResetModel()
            return False

    def _load_page(self, page: int) -> None:
        """加载指定页的数据。"""
        if self._filepath is None:
            return

        start = page * ROWS_PER_PAGE
        if self.total_rows > 0 and start >= self.total_rows:
            self._rows = []
            return

        self._rows = []
        try:
            if self.gaps is not None:
                if self.gap_key is not None:
                    self._rows = list(self.gaps.rows(self.gap_key, start, start + ROWS_PER_PAGE))
                    return
                self.gaps.verify()
            # ★ 2026-11-25：优先用**字节偏移**直接 seek。
            #
            # 原实现每次都从文件头 `for _ in range(start): next(reader)` 逐行跳过，
            # 翻到第 N 页就要解析 N×1000 行 —— 且跑在 GUI 主线程：
            #
            #     第 10 页  3.8 ms
            #     第 50 页 18.0 ms
            #     第 99 页 35.7 ms     <- 与页码线性相关
            #
            # seek 后 0.6 ms 且与页码无关（内容逐字节相同，测试有比对）。
            offset = None
            if page < len(self._byte_offsets):
                offset = self._byte_offsets[page]
            if offset is not None:
                with open(self._filepath, "rb") as raw:
                    raw.seek(offset)
                    # The BOM is special only at byte zero, not in a cell at a page boundary.
                    encoding = "utf-8-sig" if offset == 0 else "utf-8"
                    text = io.TextIOWrapper(raw, encoding=encoding, errors="replace", newline="")
                    reader = csv.reader(text)
                    count = 0
                    for row in reader:
                        self._rows.append(row)
                        count += 1
                        if count >= ROWS_PER_PAGE:
                            break
            else:
                # 兜底：偏移表不可用（旧调用方 / 同步 load_file 路径）。
                with open(self._filepath, encoding="utf-8-sig", errors="replace", newline="") as f:
                    reader = csv.reader(f)
                    next(reader, None)  # skip header
                    for _ in range(start):
                        if next(reader, None) is None:
                            break
                    count = 0
                    for row in reader:
                        self._rows.append(row)
                        count += 1
                        if count >= ROWS_PER_PAGE:
                            break
        except Exception as exc:
            _logger.warning("Failed to load page %d: %s", page, exc)
            self.last_error = str(exc)

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # type: ignore[override]  # noqa: B008
        return len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # type: ignore[override]  # noqa: B008
        return len(self._headers)

    def data(
        self,
        index: QModelIndex | QPersistentModelIndex,
        role: int = Qt.ItemDataRole.DisplayRole,
    ) -> Any:
        if not index.isValid():
            return None
        if role == Qt.ItemDataRole.DisplayRole:
            row = index.row()
            col = index.column()
            try:
                return self._rows[row][col]
            except (IndexError, TypeError):
                return ""
        return None

    def headerData(
        self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole
    ) -> Any:
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            if section < len(self._headers):
                return self._headers[section]
        return super().headerData(section, orientation, role)

    def canFetchMore(self, index: QModelIndex) -> bool:  # type: ignore[override]
        return False

    @property
    def has_index(self) -> bool:
        """Distinguish a verified empty file from a still-uncounted preview."""
        return bool(self._byte_offsets)

    @property
    def total_rows(self) -> int:
        if self.gaps is not None and self.gap_key is not None:
            return len(self.gaps.offsets[self.gap_key])
        return self._total_rows

    @property
    def total_pages(self) -> int:
        if self.total_rows == 0:
            return 0
        return max(1, (self.total_rows + ROWS_PER_PAGE - 1) // ROWS_PER_PAGE)

    @property
    def headers(self) -> list[str]:
        return list(self._headers)

    @property
    def page_rows(self) -> list[list[str]]:
        """当前已加载分页的数据行快照（供字段完整度统计使用）。"""
        return [list(row) for row in self._rows]

    def projected_row(self, row: int, columns: Sequence[int]) -> list[str]:
        """Snapshot the displayed values, including blank cells in ragged records."""
        values = self._rows[row]
        return [values[col] if col < len(values) else "" for col in columns]

    def go_to_page(self, page: int) -> None:
        """跳转到指定页码。"""
        self.last_error = None
        total = self.total_pages
        if total == 0:
            return
        page = max(0, min(page, total - 1))
        self.beginResetModel()
        self._load_page(page)
        self.endResetModel()


class ExportThread(QThread):
    """Excel 导出后台线程。

    P2-4：通过 ProgressTracker 阶段权重 + 子项计数驱动进度，
    保持旧式 progress(int) 信号发出（旧消费者不受影响）。
    """

    progress = Signal(int)
    finished_signal = Signal(bool, str)
    unified_progress = Signal(object)  # P2-4：TaskProgressEvent
    _ROWS_PER_SHEET = 500_000  # includes the repeated header
    _ESTIMATE_BYTES = 64 * 1024

    def __init__(self, filepath: Path, output_path: Path) -> None:
        super().__init__()
        self._filepath = filepath
        self._output_path = output_path

    @staticmethod
    def _rows(lines: Iterable[str], check: Callable[[], None]) -> Iterator[list[str]]:
        # Check between physical lines, even inside one quoted, multiline record.
        def checked_lines() -> Iterator[str]:
            for line in lines:
                check()
                yield line

        return csv.reader(checked_lines())

    def _estimate_rows(self, check: Callable[[], None]) -> int:
        # Only a progress estimate: never scan a large CSV twice. The real reader
        # below still checks the entire file with strict UTF-8 decoding.
        with self._filepath.open("rb") as raw:
            size = raw.seek(0, io.SEEK_END)
            raw.seek(0)
            sample = raw.read(self._ESTIMATE_BYTES)
        check()
        if not sample:
            return 0
        text = io.StringIO(sample.decode("utf-8-sig", errors="ignore"), newline="")
        records = sum(1 for _ in self._rows(text, check))
        if size <= len(sample):
            return max(0, records - 1)
        # Exclude the header and the possibly unfinished last record.
        return max(0, records - 2) * size // len(sample)

    @staticmethod
    def _save_workbook(workbook: Any, path: Path, check: Callable[[], None]) -> None:
        from datetime import UTC, datetime
        from zipfile import ZIP_DEFLATED, ZipFile

        from openpyxl.writer.excel import ExcelWriter

        class CheckedOutput(io.BufferedWriter):
            def write(self, data: Any, /) -> int:
                check()  # zipfile copies worksheet XML in chunks
                return super().write(data)

        # Use openpyxl's own archive writer, but own the handles: Workbook.save
        # only closes its ZipFile on success, which can keep a failed stage
        # locked on Windows. The outer context closes it on interruption too.
        workbook.properties.modified = datetime.now(UTC).replace(tzinfo=None)
        with path.open("wb", buffering=0) as raw, CheckedOutput(raw) as output:
            with ZipFile(output, "w", ZIP_DEFLATED, allowZip64=True) as archive:
                ExcelWriter(workbook, archive).save()

    @staticmethod
    def _discard_sheets(workbook: Any) -> None:
        # openpyxl 3.1 has no public abort for write-only mode. Closing a sheet
        # finishes its XML, but only its writer removes the sensitive temp file.
        # Never touch the process-wide registry or another export's sheets.
        for sheet in workbook.worksheets:
            writer = sheet._writer
            if writer is None:
                continue
            try:
                if not sheet.closed:
                    sheet.close()
            except Exception:  # noqa: BLE001 - preserve the original export error
                _logger.warning("Could not close Excel worksheet", exc_info=True)
            try:
                writer.cleanup()
            except FileNotFoundError:
                pass  # a preceding sheet was already archived and cleaned
            except OSError:
                _logger.warning("Could not remove temporary Excel worksheet", exc_info=True)

    def run(self) -> None:
        from omnicrawler.services.atomic_output import ConversionCancelledError, atomic_output, check_cancel
        from omnicrawler.services.progress import ProgressTracker, StageSpec

        options = {"_should_stop": self.isInterruptionRequested}

        def check() -> None:
            check_cancel(options)

        tracker = ProgressTracker(
            stages=[
                StageSpec("process", weight=8.0, display_name=_("写入 Excel"), has_items=True),
                StageSpec("save_file", weight=2.0, display_name=_("保存文件")),
            ],
            on_event=self.unified_progress.emit,
        )
        tracker.start()
        try:
            check()
            import openpyxl

            expected = self._estimate_rows(check)
            check()
            tracker.begin_stage("process", expected_items=expected)
            workbook = openpyxl.Workbook(write_only=True)
            saved = False
            try:
                sheet = workbook.create_sheet("Sheet1")
                total = 0
                with self._filepath.open(encoding="utf-8-sig", newline="") as source:
                    rows = self._rows(source, check)
                    header = [excel_safe(value) for value in next(rows, [])]
                    if header:
                        sheet.append(header)
                    used = int(bool(header))
                    for row in rows:
                        if used == self._ROWS_PER_SHEET:
                            sheet.close()
                            sheet = workbook.create_sheet(f"Sheet{len(workbook.sheetnames) + 1}")
                            if header:
                                sheet.append(header)
                            used = int(bool(header))
                        sheet.append([excel_safe(value) for value in row])
                        used += 1
                        total += 1
                        if total % 1000 == 0:
                            tracker.set_item_progress(total)
                        if total % 10000 == 0:
                            self.progress.emit(min(total // 1000, 99))
                check()
                tracker.set_item_progress(total, total)
                tracker.end_stage("process")
                tracker.begin_stage("save_file")
                with atomic_output(self._output_path, options) as staged:
                    self._save_workbook(workbook, staged, check)
                    saved = True
            finally:
                if not saved:
                    self._discard_sheets(workbook)
                workbook.close()
        except ConversionCancelledError:
            tracker.cancel()
        except Exception as exc:  # noqa: BLE001
            if self.isInterruptionRequested():
                tracker.cancel()
            else:
                tracker.fail(str(exc))
                self.finished_signal.emit(False, str(exc))
        else:
            # atomic_output's last cancel check is the commit boundary.
            tracker.finish()
            self.finished_signal.emit(True, str(self._output_path))


def compute_page_completeness(
    headers: Sequence[str], rows: Sequence[Sequence[str]]
) -> dict[str, Any]:
    """计算当前页各列的非空填充率，立即高亮空值列以暴露失效选择器。"""
    row_total = len(rows)
    col_total = len(headers)
    if row_total == 0 or col_total == 0:
        return {
            "row_count": row_total,
            "column_count": col_total,
            "overall_pct": 0.0,
            "columns": [],
            "incomplete_columns": [],
            "zero_fill_columns": [],
        }

    columns: list[dict[str, Any]] = []
    incomplete: list[dict[str, Any]] = []
    zero_fill: list[str] = []
    filled_cells = 0

    for col_idx, raw_header in enumerate(headers):
        col_name = str(raw_header).strip() or f"col_{col_idx + 1}"
        filled = 0
        for row in rows:
            cell = str(row[col_idx]).strip() if col_idx < len(row) else ""
            if cell != "":
                filled += 1
        empty = row_total - filled
        filled_cells += filled
        pct = round((filled / row_total) * 100.0, 1)
        info = {
            "header": col_name,
            "filled": filled,
            "empty": empty,
            "fill_pct": pct,
        }
        columns.append(info)
        if empty > 0:
            incomplete.append(info)
        if filled == 0:
            zero_fill.append(col_name)

    total_cells = row_total * col_total
    overall_pct = round((filled_cells / total_cells) * 100.0, 1)
    return {
        "row_count": row_total,
        "column_count": col_total,
        "overall_pct": overall_pct,
        "columns": columns,
        "incomplete_columns": incomplete,
        "zero_fill_columns": zero_fill,
    }


def format_completeness_summary(stats: Mapping[str, Any]) -> tuple[str, str]:
    """将完整度统计格式化为 (摘要文案, 状态语义名)。"""
    row_total = int(stats.get("row_count", 0))
    col_total = int(stats.get("column_count", 0))
    if row_total == 0 or col_total == 0:
        return _("字段完整度：暂无当前页数据"), "muted"

    overall_pct = float(stats.get("overall_pct", 0.0))
    incomplete = list(stats.get("incomplete_columns") or [])
    zero_fill = list(stats.get("zero_fill_columns") or [])
    if not incomplete:
        text = _("字段完整度：100%（当前页 {0} 行 · {1} 列全部非空）").format(
            row_total, col_total
        )
        return text, "success"

    details: list[str] = []
    for item in incomplete[:4]:
        header = str(item.get("header", ""))
        filled = int(item.get("filled", 0))
        details.append(f"{header} ({filled}/{row_total})")
    joined = "、".join(details)
    if len(incomplete) > 4:
        joined += _(" 等 {0} 列").format(len(incomplete))
    status = "danger" if zero_fill else "warning"
    text = _("字段完整度：{0}% · 含空值列：{1}").format(overall_pct, joined)
    return text, status


def build_row_dict(headers: Sequence[str], row_values: Sequence[str]) -> dict[str, str]:
    """把表头与单行单元格拼成有序字典（供一键复制 JSON 与结构化预览使用）。"""
    # CSV headers are positional; JSON object keys must be unique. Reserve literal
    # names up front so a blank or duplicate column never takes a later real key.
    literal_names = set(headers)
    result: dict[str, str] = {}
    next_suffix: dict[str, int] = {}
    for idx, name in enumerate(headers):
        base = name or f"col_{idx + 1}"
        key = base
        if key in result or (not name and key in literal_names):
            suffix = next_suffix.get(base, 2)
            while True:
                key = f"{base} [{suffix}]"
                suffix += 1
                if key not in literal_names and key not in result:
                    break
            next_suffix[base] = suffix
        result[key] = str(row_values[idx]) if idx < len(row_values) else ""
    return result


def format_row_inspector_text(
    row_dict: Mapping[str, str], evidence_text: str = ""
) -> str:
    """将选中行渲染为清晰的多行键值检查文本，并附带原始证据信息。"""
    lines: list[str] = [_("【当前行字段检查】")]
    empty_marker = _("（空）")
    for key, value in row_dict.items():
        if value == "":
            lines.append(f"• {key}: {empty_marker}")
        elif "\n" in value:
            indented = "\n    ".join(value.splitlines())
            lines.append(f"• {key}:\n    {indented}")
        else:
            lines.append(f"• {key}: {value}")
    if evidence_text.strip():
        lines.append("")
        lines.append(_("【关联证据 / 原始记录】"))
        lines.append(evidence_text.strip())
    return "\n".join(lines)


def _format_fulltext_results(
    query: str, total: int, results: Sequence[Mapping[str, Any]],
) -> str:
    """把全文检索命中渲染成可读文本（纯函数，便于单测）。

    每条给出：序号 / record_id / 来源 URL / 记录类型 / BM25 分数 / snippet。
    snippet 里 FTS5 用 ``<b>`` 标出命中片段 —— 这里原样保留，由阅读者自行判断；
    不做 HTML 渲染（面板是 QPlainTextEdit）。
    """
    lines: list[str] = [
        _("【全文检索】关键词：{0} · 共 {1} 条命中").format(query, total),
        "",
    ]
    for index, item in enumerate(results, 1):
        lines.append(_("{0}. {1}").format(index, str(item.get("record_id", ""))))
        lines.append(_("   来源: {0}").format(str(item.get("source_url", ""))))
        lines.append(_("   类型: {0}").format(str(item.get("record_type", ""))))
        lines.append(_("   分数: {0}").format(str(item.get("score", ""))))
        snippet = str(item.get("snippet", "")).strip()
        if snippet:
            lines.append(_("   片段: {0}").format(snippet))
        lines.append("")
    return "\n".join(lines)


class ResultTable(WorkerOwnedWidget):
    """结果查看页 — CSV 表格 + 分页 + 导出。

    CSV 索引与 JSONL 证据查找均通过后台线程执行，避免大文件阻塞 UI。
    """

    # 用户请求在证据查看器中打开某条记录
    record_selected_for_review = Signal(object)
    cell_selected_for_review = Signal(object, str)
    working_records_requested = Signal()
    verified_delivery_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAccessibleName(_("结果查看"))
        self._model = CsvStreamModel(self)
        self._model.indexing_started.connect(self._on_indexing_started)
        self._model.first_page_ready.connect(self._on_first_page_ready)
        self._model.indexing_finished.connect(self._on_indexing_finished)
        self._model.indexing_failed.connect(self._on_indexing_failed)
        self._model.indexing_cancelled.connect(self._on_indexing_cancelled)

        self._proxy = QSortFilterProxyModel(self)
        self._proxy.setSourceModel(self._model)
        self._proxy.setFilterCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self._proxy.setFilterKeyColumn(-1)
        self._current_page = 0
        #: 列宽是否已按当前文件量过（翻页不重复量，见 _fit_columns_once）
        self._columns_fitted = False
        self._export_thread: ExportThread | None = None
        self._evidence_worker: JsonlSearchWorker | None = None
        # A retired worker may still be reading; only the newest requested row should follow it.
        self._reading_evidence = False
        self._queued_evidence: tuple[Path, str] | None = None
        #: Record currently selected for evidence, and the in-flight worker target.
        self._evidence_target: str | None = None
        self._active_evidence_record: str | None = None
        # None means a stand-alone import. A workspace without JSONL still has a binding.
        self._delivery_evidence: tuple[str, Path | None] | None = None
        self._selected_evidence_field: str | None = None
        self._current_evidence_record: dict | None = None  # 当前选中的 JSONL 记录
        #: 全文检索 worker（每次检索一个；旧任务未结束时先中断它）。
        self._search_worker: RecordSearchWorker | None = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)

        view_switch = QHBoxLayout()
        working_button = QPushButton(_("本次工作记录"))
        working_button.setToolTip(_("查看当前运行的最近暂存变更，不是正式交付"))
        working_button.clicked.connect(self.working_records_requested)
        view_switch.addWidget(working_button)
        verified_button = QPushButton(_("查看工作区交付"))
        verified_button.setToolTip(_("按交付清单打开工作区现有文件；此预览不校验文件完整性，也不代表所选历史运行。"))
        verified_button.clicked.connect(self.verified_delivery_requested)
        view_switch.addWidget(verified_button)
        view_switch.addStretch()
        self._gap_worker: GapExportWorker | None = None
        self._gaps = QComboBox()
        self._gaps.setAccessibleName(_("整表空值复核"))
        self._gaps.setMinimumWidth(260)
        self._gaps.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self._gaps.setToolTip(_("按整份 CSV 的缺失字段筛选，空白和短行也计入。"))
        self._gaps.setEnabled(False)
        self._gaps.currentIndexChanged.connect(self._review_gaps)
        view_switch.addWidget(self._gaps)
        self._save_gap_button = QPushButton(_("另存全部缺失行"))
        self._save_gap_button.setToolTip(_("按原文件顺序导出跨页缺失行，仅保留可见列。请先清空本页搜索。"))
        self._save_gap_button.setEnabled(False)
        self._save_gap_button.clicked.connect(lambda: self._save_gaps())
        view_switch.addWidget(self._save_gap_button)
        self._lesson: GuidedRepair | None = None
        self._intent_editor: IntentEditor | None = None
        self._intent_origin: Path | None = None
        self._review_evidence: dict[str, tuple[str, str, str]] = {}
        self._review_field = ""
        self._original: tuple[CsvGaps, tuple[str, Path | None]] | None = None
        self._undo_review = QPushButton(_("复核版 · 撤销并返回原交付"))
        self._undo_review.setToolTip(_("保留已另存的版本和规则，恢复查看原始交付。"))
        self._undo_review.hide()
        self._undo_review.clicked.connect(self._restore_original)
        view_switch.addWidget(self._undo_review)
        layout.addLayout(view_switch)

        # 信息栏
        info_layout = QHBoxLayout()
        self._info_label = QLabel(_("未加载数据"))
        self._info_label.setTextFormat(Qt.TextFormat.PlainText)
        self._info_label.setWordWrap(True)
        self._info_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        info_layout.addWidget(self._info_label)
        info_layout.addStretch()

        self._search = QLineEdit()
        self._search.setPlaceholderText(_("搜索当前页全部字段…"))
        self._search.setClearButtonEnabled(True)
        self._search.textChanged.connect(self._apply_filter)
        info_layout.addWidget(self._search)

        # ★ B4-1：**全表**全文检索（FTS5）—— 与上面的「当前页搜索」是两件事。
        #
        # 「当前页搜索」是 QSortFilterProxyModel 上的正则过滤，只看**已加载的那一页**
        # （1000 行）；这个框查的是**整个状态库**里已采集的全部记录，走 SQLite FTS5
        # 倒排索引 + BM25 排序。两个框互不干扰：清空这个框即回到普通浏览。
        #
        # 走后台 worker（C-#13）：不在 UI 线程开连接、不开 StateStore。
        self._fulltext = QLineEdit()
        self._fulltext.setPlaceholderText(_("全文检索全部已采集记录（≥3 字符，回车执行）"))
        self._fulltext.setClearButtonEnabled(True)
        self._fulltext.setAccessibleName(_("全文检索全部已采集记录"))
        self._fulltext.returnPressed.connect(self._run_fulltext_search)
        info_layout.addWidget(self._fulltext)

        self._quality_facets_button = QPushButton(_("整次运行质量"))
        self._quality_facets_button.setToolTip(_("按指定运行 ID 查看工作区状态库中的质量统计与记录"))
        self._quality_facets_button.clicked.connect(self._choose_quality_run)
        info_layout.addWidget(self._quality_facets_button)

        # 刷新按钮
        refresh_btn = QPushButton(_("手动刷新"))
        refresh_btn.clicked.connect(self.refresh)
        info_layout.addWidget(refresh_btn)

        # 导出按钮
        export_btn = QPushButton(_("导出 Excel"))
        export_btn.clicked.connect(self._export_excel)
        info_layout.addWidget(export_btn)

        export_md_btn = QPushButton(_("导出 Markdown"))
        export_md_btn.setToolTip(_("将完整抓取结果导出为 Markdown 文件"))
        export_md_btn.clicked.connect(self._export_markdown)
        self._whole_exports = (export_btn, export_md_btn)
        info_layout.addWidget(export_md_btn)

        export_filtered_btn = QPushButton(_("导出本页筛选结果"))
        export_filtered_btn.setToolTip(_("按表格当前顺序导出可见列，仅限本页符合筛选的行。"))
        export_filtered_btn.clicked.connect(self._export_filtered_csv)
        info_layout.addWidget(export_filtered_btn)

        self._export_selected_btn = QPushButton(_("导出选中行"))
        self._export_selected_btn.setAccessibleName(_("导出当前选中的表格行"))
        self._export_selected_btn.setToolTip(_("按表格当前顺序导出选中行的可见列（快捷键 Ctrl+Shift+E）。"))
        self._export_selected_btn.clicked.connect(lambda: self.export_selected_rows_csv())
        info_layout.addWidget(self._export_selected_btn)

        self._export_selected_shortcut = QShortcut(QKeySequence("Ctrl+Shift+E"), self)
        self._export_selected_shortcut.activated.connect(lambda: self.export_selected_rows_csv())

        # 打开文件夹按钮
        open_folder_btn = QPushButton(_("打开文件夹"))
        open_folder_btn.clicked.connect(self._open_folder)
        info_layout.addWidget(open_folder_btn)

        layout.addLayout(info_layout)

        # 字段完整度摘要条（当前页列填充率检查）
        self._completeness_label = QLabel(_("字段完整度：暂无当前页数据"))
        self._completeness_label.setObjectName("completenessSummary")
        self._completeness_label.setAccessibleName(_("字段完整度摘要"))
        self._completeness_label.setProperty("status", "muted")
        self._completeness_label.setWordWrap(True)
        layout.addWidget(self._completeness_label)

        # 异步加载进度条
        self._loading_bar = QProgressBar()
        self._loading_bar.setRange(0, 0)  # 不确定模式
        self._loading_bar.setTextVisible(False)
        self._loading_bar.setVisible(False)
        self._loading_bar.setMaximumHeight(4)
        layout.addWidget(self._loading_bar)

        # 表格
        self._table = QTableView()
        self._table.setModel(self._proxy)
        header = self._table.horizontalHeader()
        assert header is not None
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        # Bound the first paint cost. Manual resizing remains available for outliers.
        header.setResizeContentsPrecision(64)
        header.setSectionsMovable(True)
        header.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        header.customContextMenuRequested.connect(self._show_header_column_menu)
        self._table.setAlternatingRowColors(True)
        self._table.setSortingEnabled(False)  # 流式加载不支持全局排序
        self._evidence = QPlainTextEdit()
        self._evidence.setReadOnly(True)
        self._evidence.setPlaceholderText(_("选择一条记录后，这里显示原始数据、字段证据和质量信息。"))

        # 证据面板容器：证据文本 + 快捷复制动作 + 打开按钮
        evidence_container = QWidget()
        evidence_container_layout = QVBoxLayout(evidence_container)
        evidence_container_layout.setContentsMargins(0, 0, 0, 0)
        evidence_container_layout.setSpacing(6)
        evidence_container_layout.addWidget(self._evidence, 1)
        self._teach = QPushButton(_("用这条记录教会补采"))
        self._teach.setToolTip(_("在正式交付中点击空白单元格，用原网页上的正确值示范。"))
        self._teach.setEnabled(False)
        self._teach.clicked.connect(self._start_lesson)
        evidence_container_layout.addWidget(self._teach)
        self._edit_intent = QPushButton(_("更正方式…"))
        self._edit_intent.setToolTip(_("选择仅改单格、本版批量、只存候选或长期规则；原交付不改。"))
        self._edit_intent.setAccessibleName(_("打开更正方式"))
        self._edit_intent.setEnabled(False)
        self._edit_intent.clicked.connect(self._start_intent)
        evidence_container_layout.addWidget(self._edit_intent)

        copy_actions_layout = QHBoxLayout()
        self._copy_row_json_btn = QPushButton(_("复制当前行 JSON"))
        self._copy_row_json_btn.setAccessibleName(_("复制当前选中行的 JSON 数据"))
        self._copy_row_json_btn.setEnabled(False)
        self._copy_row_json_btn.clicked.connect(lambda: self.copy_selected_row_json())
        copy_actions_layout.addWidget(self._copy_row_json_btn)

        self._copy_cell_btn = QPushButton(_("复制选中单元格"))
        self._copy_cell_btn.setAccessibleName(_("复制当前选中单元格内容"))
        self._copy_cell_btn.setEnabled(False)
        self._copy_cell_btn.clicked.connect(lambda: self.copy_selected_cell())
        copy_actions_layout.addWidget(self._copy_cell_btn)
        evidence_container_layout.addLayout(copy_actions_layout)

        self._open_evidence_btn = QPushButton(_("在证据查看器中打开 →"))
        self._open_evidence_btn.setEnabled(False)
        self._open_evidence_btn.clicked.connect(self._open_in_evidence_view)
        evidence_container_layout.addWidget(self._open_evidence_btn)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.addWidget(self._table)
        splitter.addWidget(evidence_container)
        splitter.setStretchFactor(0, 4)
        splitter.setStretchFactor(1, 2)
        layout.addWidget(splitter, 1)
        selection_model = self._table.selectionModel()
        assert selection_model is not None
        selection_model.currentRowChanged.connect(self._show_evidence)
        selection_model.currentChanged.connect(self._on_current_cell_changed)
        # Qt invalidates the current index silently on a model reset (e.g. paging).
        self._proxy.modelAboutToBeReset.connect(self._clear_row_inspector)

        # 分页控件
        pagination_layout = QHBoxLayout()

        self._first_btn = QPushButton("<<")
        self._first_btn.clicked.connect(self._go_first)
        pagination_layout.addWidget(self._first_btn)

        self._prev_btn = QPushButton("<")
        self._prev_btn.clicked.connect(self._go_prev)
        pagination_layout.addWidget(self._prev_btn)

        self._page_input = QSpinBox()
        self._page_input.setMinimum(1)
        self._page_input.setMaximum(1)
        self._page_input.valueChanged.connect(self._go_to_page)
        pagination_layout.addWidget(self._page_input)

        self._total_label = QLabel()
        pagination_layout.addWidget(self._total_label)

        self._next_btn = QPushButton(">")
        self._next_btn.clicked.connect(self._go_next)
        pagination_layout.addWidget(self._next_btn)

        self._last_btn = QPushButton(">>")
        self._last_btn.clicked.connect(self._go_last)
        pagination_layout.addWidget(self._last_btn)

        pagination_layout.addStretch()
        layout.addLayout(pagination_layout)

        self._filepath: Path | None = None
        # ★ 2026-12-03：证据缓存**必须有上限**。
        #
        #   键是 `record_id`，而 `record_id` **带 run_id**（见
        #   `core/record_storage_identity.py`）—— 也就是说：每跑一次任务，
        #   同一张表里的 `record_id` **全部是新的**，旧条目永远不会再命中。
        #   用户反复查看不同 run 的结果 ⇒ 无限增长，而每条都是一整条记录的证据 JSON。
        #
        #   同一仓其他缓存都有上限，只有这一张漏了。保留最新的：用户正在看的
        #   就是最近点开的那几条。
        self._evidence_cache: dict[str, dict] = {}
        self._selected_row_dict: dict[str, str] | None = None
        self._scope_database: Path | None = None
        self._scope_run_id: str | None = None
        self.refresh_from_origin: Callable[[], None] | None = None
        self._update_pagination()

    # ---- 公共 API ----

    @property
    def current_path(self) -> Path | None:
        """当前已加载的 CSV 路径（无则 None）——供主窗口刷新结果页使用（§A-34）。"""
        return self._filepath

    def update_completeness_summary(self) -> dict[str, Any]:
        """重算当前页各列非空填充率并更新摘要条。"""
        stats = compute_page_completeness(self._model.headers, self._model.page_rows)
        text, status = format_completeness_summary(stats)
        self._completeness_label.setText(text)
        if self._completeness_label.property("status") != status:
            self._completeness_label.setProperty("status", status)
            repolish_widget(self._completeness_label)
        return stats

    def selected_row_dict(self) -> dict[str, str] | None:
        """返回当前选中行的键值字典；未选中时返回 None。"""
        proxy_index = self._table.currentIndex()
        if proxy_index.isValid():
            source_index = self._proxy.mapToSource(proxy_index)
            return self._row_dict_for_source_row(source_index.row())
        return None

    def _row_dict_for_source_row(self, source_row: int) -> dict[str, str] | None:
        headers = self._model.headers
        if source_row < 0 or source_row >= self._model.rowCount() or not headers:
            return None
        values = [
            str(self._model.data(self._model.index(source_row, col)) or "")
            for col in range(len(headers))
        ]
        return build_row_dict(headers, values)

    def copy_selected_row_json(self) -> str:
        """复制当前选中行为格式化 JSON 字符串并返回（未选中返回空串）。"""
        row_data = self.selected_row_dict()
        if row_data is None:
            return ""
        payload = json.dumps(row_data, ensure_ascii=False, indent=2)
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(payload)
        self._info_label.setText(_("已复制当前行 JSON 到剪贴板"))
        return payload

    def copy_selected_cell(self) -> str:
        """复制当前选中单元格内容并返回（未选中返回空串）。"""
        proxy_index = self._table.currentIndex()
        if not proxy_index.isValid():
            return ""
        value = str(self._proxy.data(proxy_index) or "")
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(value)
        self._info_label.setText(_("已复制选中单元格内容到剪贴板"))
        return value

    def _on_current_cell_changed(
        self, current: QModelIndex, _previous: QModelIndex
    ) -> None:
        valid = current.isValid()
        self._copy_cell_btn.setEnabled(valid)
        self._copy_row_json_btn.setEnabled(valid)
        self._teach.setEnabled(valid and self._can_teach(current))
        self._edit_intent.setEnabled(valid and self._can_edit_intent(current))
        if valid and self._model.headers and 0 <= current.column() < len(self._model.headers):
            col_idx = current.column()
            col_name = self._model.headers[col_idx]
            if self._delivery_evidence is not None:
                # Moving horizontally changes the evidence field without a row change.
                self._selected_evidence_field = col_name
            vals = [
                str(row[col_idx]).strip()
                for row in self._model.page_rows
                if col_idx < len(row) and str(row[col_idx]).strip()
            ]
            total = self._model.rowCount()
            unique_cnt = len(set(vals))
            self._info_label.setText(
                _("列「{0}」：非空 {1}/{2} · 唯一值 {3} 个").format(
                    col_name, len(vals), total, unique_cnt
                )
            )

    def _can_teach(self, index: QModelIndex) -> bool:
        if not index.isValid() or not self._delivery_evidence or not self._filepath or not self._model.gaps:
            return False
        owner, log = self._delivery_evidence
        return bool(owner and self._filepath.name == "records.csv" and self._filepath.parent.name == "output"
                    and log == self._filepath.with_name("records.jsonl")
                    and "record_id" in self._model.headers and not str(index.data() or "").strip())

    def _start_lesson(self) -> None:
        current = self._table.currentIndex()
        if not self._can_teach(current) or not self._filepath or not self._delivery_evidence:
            return
        assert self._model.gaps is not None
        try:
            self._model.gaps.verify()
        except (OSError, ValueError) as exc:
            self._gap_error(str(exc))
            return
        row = self._row_dict_for_source_row(self._proxy.mapToSource(current).row())
        if not row or not row.get("record_id"):
            return
        field = self._model.headers[current.column()]
        lesson = Lesson(self._filepath, self._delivery_evidence[0], field, row["record_id"])
        context = "\n".join(f"{k}  {v}" for k, v in row.items() if v)
        self._lesson = GuidedRepair(self, lesson, context)
        self._lesson.published.connect(self._show_reviewed)
        panel = self._lesson
        panel.destroyed.connect(lambda: self._lesson_closed(panel))
        self._lesson.show()

    def _can_edit_intent(self, index: QModelIndex) -> bool:
        if not index.isValid() or not self._filepath:
            return False
        if 0 > index.column() or index.column() >= len(self._model.headers):
            return False
        if self._model.headers[index.column()] in {"record_id", "source_url"}:
            return False
        formal = bool(self._delivery_evidence) and self._filepath.name == "records.csv" and self._filepath.parent.name == "output"
        effective = (self._intent_origin is not None and self._filepath.parent == self._intent_origin.parent
                     and self._filepath.name.startswith("effective-") and self._filepath.suffix == ".csv")
        return formal or effective

    def _start_intent(self) -> None:
        current = self._table.currentIndex()
        if not self._can_edit_intent(current) or not self._filepath:
            return
        try:
            self._model.gaps.verify() if self._model.gaps is not None else None
        except (OSError, ValueError) as exc:
            self._gap_error(str(exc))
            return
        row = self._row_dict_for_source_row(self._proxy.mapToSource(current).row())
        if not row or not row.get("record_id"):
            return
        field = self._model.headers[current.column()]
        base_path = self._intent_origin or self._filepath
        base_row: dict[str, str] | None = None
        if self._intent_origin is not None:
            with base_path.open(encoding="utf-8-sig", newline="") as stream:
                base_row = next((item for item in csv.DictReader(stream)
                                 if item.get("record_id") == row["record_id"]), None)
        source_row = base_row or row
        scope_field = next((name for name in ("scope", "segment", "label_type") if name in source_row), "scope")
        editor = IntentEditor(self, base_path, row["record_id"], field,
                              "" if row.get(field) is None else str(row.get(field)),
                              str(source_row.get(scope_field, "")), scope_field,
                              base_value=str(source_row.get(field, "")))
        self._intent_editor = editor
        editor.effective_ready.connect(self._show_effective)
        editor.show()

    def _show_effective(self, path: str) -> None:
        origin = self._intent_origin
        if origin is None and self._filepath is not None and self._filepath.name == "records.csv":
            origin = self._filepath
        if origin is None:
            return
        self._intent_origin = origin
        self._search.clear()
        if self.load_csv(Path(path), delivery_evidence=None):
            self._info_label.setText(_("有效视图已重放；封存原件未改"))

    def _lesson_closed(self, panel: GuidedRepair) -> None:
        if self._lesson is panel:
            self._lesson = None

    def _show_reviewed(self, path: Path) -> None:
        if not self._lesson or self.sender() is not self._lesson or not self._model.gaps or not self._delivery_evidence:
            return
        evidence = self._lesson.approved_evidence()
        field = self._lesson.lesson.field
        original = self._model.gaps, self._delivery_evidence
        self._lesson = None
        self._search.clear()
        if self.load_csv(path):
            self._original = original
            self._review_evidence = evidence
            self._review_field = field
            self._undo_review.show()

    def _restore_original(self) -> None:
        if self._original:
            gaps, binding = self._original
            try:
                gaps.verify()
            except (OSError, ValueError) as exc:
                self._gap_error(str(exc))
                return
            self._search.clear()
            self.load_csv(gaps.path, delivery_evidence=binding)

    def set_column_hidden(self, column: int, hidden: bool) -> bool:
        """切换单列显隐（至少保留 1 列可见，避免整表被隐藏成空白）。"""
        total_cols = len(self._model.headers)
        if column < 0 or column >= total_cols:
            return False
        if hidden:
            visible_count = sum(
                1 for idx in range(total_cols) if not self._table.isColumnHidden(idx)
            )
            if visible_count <= 1:
                return False
        self._table.setColumnHidden(column, hidden)
        return True

    def show_all_columns(self) -> None:
        """恢复全部列为可见状态。"""
        for idx in range(len(self._model.headers)):
            self._table.setColumnHidden(idx, False)

    def _show_header_column_menu(self, pos: QPoint) -> None:
        headers = self._model.headers
        if not headers:
            return
        menu = QMenu(self)
        menu.setAccessibleName(_("表头列显隐菜单"))
        for idx, name in enumerate(headers):
            act = QAction(name, menu)
            act.setCheckable(True)
            act.setChecked(not self._table.isColumnHidden(idx))
            act.toggled.connect(lambda checked, c=idx: self.set_column_hidden(c, not checked))
            menu.addAction(act)
        menu.addSeparator()
        reset_act = QAction(_("显示全部列"), menu)
        reset_act.triggered.connect(self.show_all_columns)
        menu.addAction(reset_act)
        header = self._table.horizontalHeader()
        if header is not None:
            menu.exec(header.mapToGlobal(pos))

    def export_selected_rows_csv(self, output_path: Path | None = None) -> int:
        """将当前选中的表格行导出为 CSV（带公式注入防护），返回写出的数据行数。"""
        headers = self._model.headers
        if not headers:
            if output_path is None:
                QMessageBox.information(self, _("提示"), _("当前没有可导出的表格数据"))
            return 0
        sel_model = self._table.selectionModel()
        proxy_rows: list[int] = []
        if sel_model is not None:
            proxy_rows = sorted({idx.row() for idx in sel_model.selectedIndexes()})
        if not proxy_rows:
            if output_path is None:
                QMessageBox.information(self, _("提示"), _("请先在结果表中选中至少一行记录"))
            return 0
        default_stem = (self._filepath.stem if self._filepath else "records") + "_selected.csv"
        return self._export_page_rows(
            proxy_rows, title=_("导出选中行"), default_name=default_stem, output_path=output_path,
        )

    def _visible_columns(self) -> list[int]:
        header = self._table.horizontalHeader()
        assert header is not None
        ordered = (header.logicalIndex(visual) for visual in range(header.count()))
        return [col for col in ordered if not header.isSectionHidden(col)]

    def _export_page_rows(
        self, proxy_rows: Sequence[int], *, title: str, default_name: str, output_path: Path | None = None,
    ) -> int:
        columns = self._visible_columns()
        if not columns or not proxy_rows:
            return 0

        # A modal picker can deliver queued model changes. Snapshot only the
        # visible projection of this page before opening it, not live proxy indices.
        headers = self._model.headers
        snapshot = [[headers[col] for col in columns]]
        for row in proxy_rows:
            source = self._proxy.mapToSource(self._proxy.index(row, columns[0]))
            snapshot.append(self._model.projected_row(source.row(), columns))

        if output_path is None:
            chosen, _flt = QFileDialog.getSaveFileName(self, title, default_name, _("CSV 文件 (*.csv)"))
            if not chosen:
                return 0
            target = Path(chosen)
        else:
            target = Path(output_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.writer(handle)
            for values in snapshot:
                # CSV has no Excel cell-length limit; preserve full text while
                # applying the same spreadsheet-safe quoting to headers and data.
                writer.writerow([excel_safe(value, max_length=len(value)) for value in values])
        count = len(snapshot) - 1
        if output_path is None:
            QMessageBox.information(self, _("导出成功"), _("已导出 {0} 行到：{1}").format(count, target))
        return count

    def clear(self, message: str, *, database: Path | None = None, run_id: str | None = None) -> None:
        """Forget all rows, derived data and actions from the previous result."""
        self._filepath = None
        self._delivery_evidence = None
        self._original = None
        self._review_evidence.clear()
        self._review_field = ""
        self._undo_review.hide()
        self._scope_database, self._scope_run_id = database, run_id
        self._model.clear()
        self._clear_page_context()
        self._loading_bar.hide()
        self._info_label.setText(message)

    def _clear_page_context(self) -> None:
        """Drop row-derived actions even on same-path reload, failure or cancellation."""
        if self._lesson:
            self._lesson.close()
            self._lesson = None
        self._teach.setEnabled(False)
        self._edit_intent.setEnabled(False)
        if self._intent_editor is not None:
            self._intent_editor.close()
            self._intent_editor = None
        self._cancel_fulltext_search()
        if self._gap_worker is not None:
            self._gap_worker.requestInterruption()
        self._gaps.clear()
        self._gaps.setEnabled(False)
        self._sync_gap_actions()
        self._evidence_cache.clear()
        self._clear_row_inspector()
        self._current_page = 0
        self._update_pagination()

    def _clear_row_inspector(self) -> None:
        """Retire the previous row before any queued evidence can update the inspector."""
        self._queued_evidence = None
        self._evidence_target = None
        self._active_evidence_record = None
        if self._evidence_worker is not None:
            self._evidence_worker.requestInterruption()
            self._evidence_worker = None
        self._selected_row_dict = self._current_evidence_record = None
        self._selected_evidence_field = None
        self._teach.setEnabled(False)
        self._edit_intent.setEnabled(False)
        self._open_evidence_btn.setEnabled(False)
        self._copy_row_json_btn.setEnabled(False)
        self._copy_cell_btn.setEnabled(False)
        self._evidence.clear()
        self._evidence.setPlaceholderText(_("选择一条记录后，这里显示原始数据、字段证据和质量信息。"))

    def load_csv(
        self, filepath: Path, *, delivery_evidence: tuple[str, Path | None] | None = None,
    ) -> bool:
        """异步加载 CSV 文件。

        立即返回 True 表示已派发索引任务。
        表头与行计数到位后通过 indexing_finished 信号回调更新 UI。
        """
        if not filepath.is_file():
            self.clear(_("未找到结果文件，请确认爬虫已正确输出。点击【手动刷新】重试。"))
            return False
        if (self._intent_origin is not None and not
                (filepath.parent == self._intent_origin.parent and filepath.name.startswith("effective-")
                 and filepath.suffix == ".csv")):
            self._intent_origin = None
        if self._filepath is not None and self._filepath != filepath:
            self.clear("")
        self._filepath = filepath
        self._delivery_evidence = delivery_evidence
        self._current_page = 0
        self._info_label.setText(_("正在加载结果…"))
        self._model.load_file_async(filepath)
        return True

    # ---- 异步回调（在主线程执行） ----

    def _on_indexing_started(self) -> None:
        """索引任务开始：显示加载指示。"""
        self._clear_page_context()
        self._reset_columns_fitted()
        self._loading_bar.setVisible(True)
        self._info_label.setText(_("正在索引 CSV 行…"))

    def _on_first_page_ready(self) -> None:
        """The first page is usable now; later pages remain locked until EOF."""
        self._show_row_count_status()
        self.update_completeness_summary()
        self._fit_columns_once()
        if self._model.rowCount():
            self._fade_in_widget(self._table)

    def _on_indexing_finished(self, _total_rows: int) -> None:
        """索引任务完成：更新信息栏与分页控件。"""
        self._teach.setEnabled(self._can_teach(self._table.currentIndex()))
        self._edit_intent.setEnabled(self._can_edit_intent(self._table.currentIndex()))
        gaps = self._model.gaps
        if gaps is not None:
            if gaps.overflow:
                self._gaps.addItem(_("空值索引超限，仅支持本页复核"))
            elif not gaps.offsets:
                self._gaps.addItem(_("整表无空值") if _total_rows else _("整表无记录"))
            else:
                count = len(gaps.offsets[-1])
                self._gaps.addItem(_("整表 · {0:,} / {1:,} 行有缺失").format(count, _total_rows))
                self._gaps.addItem(_("任意字段缺失 · {:,} 行").format(count), -1)
                for col, name in enumerate(self._model.headers):
                    if col in gaps.offsets:
                        self._gaps.addItem(_("[{0}] {1} · 缺 {2:,} 行").format(
                            col + 1, name, len(gaps.offsets[col])), col)
                self._gaps.setEnabled(True)
        self._loading_bar.setVisible(False)
        self._show_row_count_status()
        self._update_pagination()

    def _review_gaps(self, index: int) -> None:
        key = self._gaps.currentData()
        if index < 0 or key == self._model.gap_key:
            return
        self._search.clear()
        self._model.gap_key = key
        self._current_page = 0
        self._model.go_to_page(0)
        if key is not None and key >= 0 and self._proxy.rowCount():
            self._table.scrollTo(self._proxy.index(0, key))
        self._sync_gap_actions()
        self._show_row_count_status()
        self._update_pagination()
        self._warn_if_page_error()

    def _sync_gap_actions(self) -> None:
        active = self._model.gap_key is not None
        for button in self._whole_exports:
            button.setEnabled(not active)
        busy = self._gap_worker is not None
        self._save_gap_button.setText(_("取消另存") if busy else _("另存全部缺失行"))
        self._save_gap_button.setEnabled(busy or (active and not self._search.text()))

    def _save_gaps(self, target: Path | None = None) -> None:
        if self._gap_worker is not None:
            self._gap_worker.requestInterruption()
            return
        gaps, key = self._model.gaps, self._model.gap_key
        if gaps is None or key is None or self._search.text():
            return
        columns, headers = self._visible_columns(), self._model.headers
        if target is None:
            chosen, __ = QFileDialog.getSaveFileName(
                self, _("另存所有缺失行到新文件"), "review.csv", _("CSV 文件 (*.csv)"))
            if not chosen or gaps is not self._model.gaps or key != self._model.gap_key:
                return
            target = Path(chosen)
        worker = GapExportWorker(self, gaps, key, headers, columns, target)
        self._gap_worker = worker
        self._sync_gap_actions()
        worker.succeeded.connect(self._gaps_saved)
        worker.failed.connect(self._gap_error)
        worker.finished.connect(self._gap_finished)
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _gaps_saved(self, count: object) -> None:
        from ..widgets.toast import ToastManager
        ToastManager.instance().success(_("已另存 {} 行缺失记录").format(count))

    def _gap_error(self, message: str) -> None:
        from ..widgets.toast import ToastManager
        ToastManager.instance().warning(message)

    def _gap_finished(self) -> None:
        self._gap_worker = None
        self._sync_gap_actions()

    def _show_row_count_status(self) -> None:
        if self._model.has_index:
            template = _("缺失记录 {:,} 行") if self._model.gap_key is not None else _("共 {:,} 行")
            self._info_label.setText(template.format(self._model.total_rows))
        elif self._model.rowCount():
            shown = _("当前页显示 {0} / {1} 行").format(self._proxy.rowCount(), self._model.rowCount())
            self._info_label.setText(f"{shown} · " + _("正在索引 CSV 行…"))

    def _fade_in_widget(self, widget: QWidget) -> None:
        """对指定控件播放 200ms 淡入动画。"""
        effect = QGraphicsOpacityEffect(widget)
        effect.setOpacity(0.0)
        widget.setGraphicsEffect(effect)
        anim = QPropertyAnimation(effect, b"opacity", widget)
        anim.setDuration(200)
        anim.setStartValue(0.0)
        anim.setEndValue(1.0)
        anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        anim.start(QPropertyAnimation.DeletionPolicy.DeleteWhenStopped)

    def _on_indexing_failed(self, message: str) -> None:
        """索引任务失败：提示错误。"""
        self._clear_page_context()
        self._loading_bar.setVisible(False)
        self._info_label.setText(_("加载失败：{0}").format(message))

    def _on_indexing_cancelled(self) -> None:
        """索引任务被取消：复位加载指示。"""
        self._clear_page_context()
        self._loading_bar.setVisible(False)
        self._info_label.setText(_("索引已取消"))

    def _apply_filter(self, text: str) -> None:
        self._sync_gap_actions()
        self._proxy.setFilterRegularExpression(QRegularExpression(QRegularExpression.escape(text)))
        self._info_label.setText(
            _("当前页显示 {0} / {1} 行").format(self._proxy.rowCount(), self._model.rowCount())
        )

    def _render_inspector(self, evidence_text: str = "") -> None:
        if self._selected_row_dict is not None:
            self._evidence.setPlainText(
                format_row_inspector_text(self._selected_row_dict, evidence_text)
            )
        else:
            self._evidence.setPlainText(evidence_text)

    def _show_evidence(self, proxy_index: QModelIndex, _previous: QModelIndex) -> None:
        self._clear_row_inspector()  # Includes cache hits, rows without an ID, and empty filters.
        self._teach.setEnabled(self._can_teach(proxy_index))
        self._edit_intent.setEnabled(self._can_edit_intent(proxy_index))
        if not proxy_index.isValid():
            return
        source_index = self._proxy.mapToSource(proxy_index)
        self._selected_row_dict = self._row_dict_for_source_row(source_index.row())
        column = source_index.column()
        if self._delivery_evidence is not None and 0 <= column < len(self._model.headers):
            self._selected_evidence_field = self._model.headers[column]
        self._copy_row_json_btn.setEnabled(self._selected_row_dict is not None)
        self._copy_cell_btn.setEnabled(True)
        self._queued_evidence = None
        self._evidence_target = None
        if not self._filepath:
            self._render_inspector()
            return
        try:
            record_column = self._model.headers.index("record_id")
        except ValueError:
            self._render_inspector(_("当前 CSV 不包含 record_id，无法关联字段证据。"))
            return
        record_id = str(self._model.data(self._model.index(source_index.row(), record_column)) or "")
        if not record_id:
            self._render_inspector()
            return
        self._evidence_target = record_id

        if self._original is not None:
            receipt = self._review_evidence.get(record_id)
            if receipt is None:
                self._render_inspector(_("这条记录未改动。返回原交付可查看采集证据。"))
                return
            url, value, text = receipt
            shown = self._selected_row_dict or {}
            if (shown.get("source_url") != url
                    or shown.get(self._review_field) != excel_safe(value, max_length=len(value))):
                self._render_inspector(_("当前行与补采回执不一致，无法关联。"))
                return
            self._render_inspector(text)
            return
        if self._delivery_evidence is not None:
            owner, jsonl = self._delivery_evidence
            if not owner.strip():
                self._render_inspector(_("交付清单缺少运行 ID，无法确认字段证据归属。"))
                return
            if jsonl is None:
                self._render_inspector(_("本次交付清单没有可用的 JSONL 证据文件。"))
                return
        else:
            jsonl = self._filepath.with_name("records.jsonl")
        if not jsonl.is_file():
            self._render_inspector(_("未找到配套的 JSONL 证据文件。"))
            return

        record = self._evidence_cache.get(record_id)
        if record is not None:
            self._display_evidence(record)
            return

        # 异步查找证据，避免大 JSONL 阻塞 UI
        self._render_inspector(_(f"正在查找记录 {record_id} 的证据…"))
        self._evidence.setPlaceholderText(_(f"正在查找记录 {record_id} 的证据…"))
        self._queued_evidence = (jsonl, record_id)
        self._start_next_evidence_lookup()

    def _start_next_evidence_lookup(self) -> None:
        if self._reading_evidence or self._queued_evidence is None:
            return
        jsonl, record_id = self._queued_evidence
        self._queued_evidence = None
        self._reading_evidence = True
        self._active_evidence_record = record_id
        owner = self._delivery_evidence[0] if self._delivery_evidence is not None else None
        self._evidence_worker = JsonlSearchWorker(jsonl, record_id, expected_run_id=owner, parent=self)
        self._evidence_worker.found.connect(self._on_evidence_found)
        self._evidence_worker.not_found.connect(self._on_evidence_not_found)
        self._evidence_worker.failed.connect(self._on_evidence_failed)
        self._evidence_worker.interrupted.connect(self._on_evidence_interrupted)
        self._evidence_worker.finished.connect(self._on_evidence_worker_finished)
        self._evidence_worker.finished.connect(self._evidence_worker.deleteLater)
        self._evidence_worker.start()

    def cancel_queued_evidence(self) -> None:
        """Do not start another lookup after the window has begun closing."""
        if self._queued_evidence is not None:
            self._queued_evidence = None
            self._render_inspector(_("证据查找已取消"))

    def _on_evidence_found(self, record_id: str, record: dict) -> None:
        """证据查找成功回调（主线程）。"""
        if self.sender() is not self._evidence_worker:
            return
        self._evidence_cache[record_id] = record
        while len(self._evidence_cache) > _EVIDENCE_CACHE_MAX:
            # FIFO：淘汰最早写入的那条。
            self._evidence_cache.pop(next(iter(self._evidence_cache)), None)
        if record_id != self._evidence_target or self._active_evidence_record != record_id:
            return
        self._display_evidence(record)

    def _display_evidence(self, record: dict) -> None:
        self._current_evidence_record = record
        self._evidence.setPlaceholderText(_("选择一条记录后，这里显示原始数据、字段证据和质量信息。"))
        text = json.dumps(record, ensure_ascii=False, indent=2, default=str)
        if self._delivery_evidence is None:
            text = _("手动导入的配套 JSONL，未核实运行归属。") + "\n" + text
        self._render_inspector(text)
        self._open_evidence_btn.setEnabled(True)

    def _on_evidence_not_found(self, record_id: str) -> None:
        """证据查找未命中回调（主线程）。"""
        if self.sender() is not self._evidence_worker:
            return
        if record_id != self._evidence_target or self._active_evidence_record != record_id:
            return
        self._current_evidence_record = None
        self._open_evidence_btn.setEnabled(False)
        self._evidence.setPlaceholderText(_("选择一条记录后，这里显示原始数据、字段证据和质量信息。"))
        message = (_("未找到与交付运行和记录 ID 均匹配的 JSONL 证据。")
                   if self._delivery_evidence is not None else _("配套 JSONL 中未找到此记录。"))
        self._render_inspector(message)

    def _on_evidence_failed(self, message: str) -> None:
        """证据查找失败回调（主线程）。"""
        if self.sender() is not self._evidence_worker:
            return
        if self._active_evidence_record != self._evidence_target:
            return
        self._current_evidence_record = None
        self._open_evidence_btn.setEnabled(False)
        self._evidence.setPlaceholderText(_("选择一条记录后，这里显示原始数据、字段证据和质量信息。"))
        self._render_inspector(_(f"证据加载失败：{message}"))

    def _on_evidence_interrupted(self) -> None:
        """证据查找被取消（主线程）。仅当前任务有效。"""
        if self.sender() is not self._evidence_worker:
            return  # 旧任务迟到的取消信号，已被新任务取代
        if self._active_evidence_record != self._evidence_target:
            return
        self._current_evidence_record = None
        self._open_evidence_btn.setEnabled(False)
        self._evidence.setPlaceholderText(_("选择一条记录后，这里显示原始数据、字段证据和质量信息。"))
        self._render_inspector(_("证据查找已取消"))

    def _on_evidence_worker_finished(self) -> None:
        """线程结束后清理引用。"""
        sender = self.sender()
        if sender is self._evidence_worker:
            self._evidence_worker = None
            self._active_evidence_record = None
        self._reading_evidence = False
        self._start_next_evidence_lookup()

    def _open_in_evidence_view(self) -> None:
        """触发信号：在证据查看器中打开当前记录。"""
        record = self._current_evidence_record
        if record is None:
            return
        field = self._selected_evidence_field
        owner = self._delivery_evidence[0] if self._delivery_evidence is not None else None
        if owner and record.get("run_id") == owner and field:
            data, evidence = record.get("data"), record.get("evidence")
            if ((isinstance(data, dict) and field in data)
                    or (isinstance(evidence, dict) and field in evidence and not field.startswith("_"))):
                self.cell_selected_for_review.emit(record, field)
                return
        self.record_selected_for_review.emit(record)

    def _export_filtered_csv(self) -> None:
        if self._proxy.rowCount() == 0:
            QMessageBox.information(self, _("导出筛选结果"), _("当前没有可导出的筛选结果。"))
            return
        self._export_page_rows(
            range(self._proxy.rowCount()), title=_("导出本页筛选结果"), default_name="filtered_records.csv",
        )

    def _export_markdown(self) -> None:
        """导出完整结果为 Markdown 文件。"""
        if not self._filepath or not self._filepath.is_file():
            QMessageBox.information(self, _("提示"), _("请先加载 CSV 文件"))
            return

        output_path, _selected_filter = QFileDialog.getSaveFileName(
            self, _("导出 Markdown"), self._filepath.stem + ".md",
            _("Markdown 文件 (*.md)"),
        )
        if not output_path:
            return

        # S3.1.1：Markdown 导出移入后台线程（大表不冻结界面）
        from ..core.background_worker import BackgroundWorker, run_worker

        filepath = self._filepath
        jsonl = filepath.with_name("records.jsonl")
        target = Path(output_path)

        class _MarkdownExportWorker(BackgroundWorker):
            def work(self) -> str:
                from omnicrawler.services.markdown_export import export_results_markdown

                export_results_markdown(
                    csv_path=filepath,
                    jsonl_path=jsonl if jsonl.is_file() else None,
                    output_path=target,
                    include_evidence=True,
                )
                return str(target)

        run_worker(
            _MarkdownExportWorker(),
            on_succeeded=lambda path: QMessageBox.information(
                self, _("导出成功"), _(f"已导出到: {path}")
            ),
            on_failed=lambda error: QMessageBox.critical(self, _("导出失败"), error),
        )

    def refresh(self) -> None:
        """手动刷新。"""
        if self.refresh_from_origin is not None:
            self.refresh_from_origin()
        elif self._filepath:
            self.load_csv(self._filepath, delivery_evidence=self._delivery_evidence)

    # ---- 分页 ----

    def _update_pagination(self) -> None:
        """更新分页控件状态。"""
        total_pages = self._model.total_pages
        current = self._current_page + 1  # 1-based display

        self._page_input.blockSignals(True)
        minimum = 0 if self._model.has_index and not total_pages else 1
        self._page_input.setRange(minimum, max(minimum, total_pages))
        self._page_input.setValue(current)
        self._page_input.blockSignals(False)

        self._page_input.setEnabled(total_pages > 1)
        self._total_label.setText(f"/ {total_pages}" if self._model.has_index else "/ …")

        self._first_btn.setEnabled(self._current_page > 0)
        self._prev_btn.setEnabled(self._current_page > 0)
        self._next_btn.setEnabled(self._current_page < total_pages - 1)
        self._last_btn.setEnabled(self._current_page < total_pages - 1)
        self.update_completeness_summary()

    def _warn_if_page_error(self) -> None:
        """A17：翻页加载失败时给用户可见提示（不再静默）。"""
        if self._model.last_error:
            from ..widgets.toast import ToastManager
            ToastManager.instance().warning(_("翻页失败: {0}").format(self._model.last_error))
            self._model.last_error = None

    def _fit_columns_once(self) -> None:
        """按当前页内容自适应列宽 —— **每份文件只做一次**。

        ★ 2026-11-25：原先 5 个翻页入口（首/上/下/末/跳转）各自调
        `resizeColumnsToContents()`，而它要扫描当前页全部 1000 行算宽度。
        实测 **67.4 ms/次**，占整次翻页的 93%（翻页总耗时 72 ms）。

        列宽与「第几页」无关 —— 同一份 CSV 的列语义不变，用户翻到第 2 页
        不需要重新量一遍。所以只在新文件载入后做一次；翻页不再做。

        代价：如果某一页出现特别长的值，该列不会自动变宽（用户可手动拖）。
        这是刻意取舍 —— 翻页从 72 ms 降到 5 ms，而「某页有超长值」是少数情况。
        """
        if self._columns_fitted:
            return
        self._columns_fitted = True
        self._table.resizeColumnsToContents()

    def _reset_columns_fitted(self) -> None:
        """新文件载入时复位，让下一份文件重新量一次列宽。"""
        self._columns_fitted = False

    def _go_first(self) -> None:
        if self._current_page > 0:
            self._current_page = 0
            self._model.go_to_page(self._current_page)
            self._update_pagination()
            self._fit_columns_once()
            self._warn_if_page_error()

    def _go_prev(self) -> None:
        if self._current_page > 0:
            self._current_page -= 1
            self._model.go_to_page(self._current_page)
            self._update_pagination()
            self._fit_columns_once()
            self._warn_if_page_error()

    def _go_next(self) -> None:
        if self._current_page < self._model.total_pages - 1:
            self._current_page += 1
            self._model.go_to_page(self._current_page)
            self._update_pagination()
            self._fit_columns_once()
            self._warn_if_page_error()

    def _go_last(self) -> None:
        last = max(0, self._model.total_pages - 1)
        if self._current_page != last:
            self._current_page = last
            self._model.go_to_page(self._current_page)
            self._update_pagination()
            self._fit_columns_once()
            self._warn_if_page_error()

    def _go_to_page(self, page: int) -> None:
        """页码输入跳转。"""
        # 已通过 setMaximum 限制范围
        actual = page - 1  # 转为 0-based
        if actual != self._current_page and 0 <= actual < self._model.total_pages:
            self._current_page = actual
            self._model.go_to_page(self._current_page)
            self._warn_if_page_error()
            self._update_pagination()
            self._fit_columns_once()

    # ---- 导出 ----

    def _export_excel(self) -> None:
        """导出为 Excel。"""
        if not self._filepath or not self._filepath.is_file():
            QMessageBox.information(self, _("提示"), _("请先加载 CSV 文件"))
            return

        output_path, _selected_filter = QFileDialog.getSaveFileName(
            self, _("导出 Excel"), self._filepath.stem + ".xlsx",
            _("Excel 文件 (*.xlsx)"),
        )
        if not output_path:
            return

        progress = QProgressDialog(_("正在导出 Excel..."), _("取消"), 0, 0, self)
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.show()

        self._export_thread = ExportThread(self._filepath, Path(output_path))
        self._export_thread.setParent(self)
        # S3.1.9：取消按钮真正中断导出线程
        progress.canceled.connect(self._export_thread.requestInterruption)
        self._export_thread.finished_signal.connect(
            lambda ok, msg: self._on_export_finished(ok, msg, progress)
        )
        self._export_thread.start()

    def _on_export_finished(self, ok: bool, msg: str, progress: QProgressDialog) -> None:
        """导出完成处理。"""
        progress.close()
        if ok:
            QMessageBox.information(self, _("导出成功"), _(f"已导出到: {msg}"))
        else:
            QMessageBox.critical(self, _("导出失败"), msg)

    # ---- B4-1：全表全文检索（FTS5，后台 worker）----

    def _state_database(self) -> Path | None:
        """从当前已加载的 CSV 定位状态库（``state.sqlite3``）。

        结果 CSV 在 ``<workspace>/output/records.csv`` 或 ``<workspace>/records.csv``，
        状态库在 ``<workspace>/state.sqlite3`` —— 向上找两层即可。找不到返回 None，
        由调用方给用户一条可操作的提示。
        """
        if self._filepath is None:
            return None
        for parent in (self._filepath.parent, self._filepath.parent.parent):
            candidate = parent / "state.sqlite3"
            if candidate.is_file():
                return candidate
        return None

    def _choose_quality_run(self) -> None:
        database = self._scope_database or self._state_database()
        if database is None:
            QMessageBox.information(
                self, _("整次运行质量"), _("未计算：未在当前结果附近找到工作区状态库 state.sqlite3。"),
            )
            return
        self.open_quality_facets(database, run_id=self._scope_run_id)

    def open_quality_facets(self, database: Path, *, run_id: str | None = None) -> ResultFacetsDialog:
        """Open a separately scoped dialog; callers may prefill a known run identity."""
        dialog = ResultFacetsDialog(database, self, run_id=run_id)
        dialog.open()
        return dialog

    def _run_fulltext_search(self) -> None:
        """对整个状态库执行全文检索（不阻塞 UI）。"""
        from ..widgets.toast import ToastManager

        needle = self._fulltext.text().strip()
        if not needle:
            # 清空即回到普通浏览：把检索结果面板收掉。
            self._clear_fulltext_results()
            return
        database = self._state_database()
        if database is None:
            ToastManager.instance().warning(
                _("未找到状态库 state.sqlite3；全文检索需要已采集的任务工作区")
            )
            return
        self._cancel_fulltext_search()
        self._info_label.setText(_("正在检索「{0}」…").format(needle))
        self._search_worker = RecordSearchWorker(database, needle, parent=self)
        self._search_worker.finished_search.connect(self._on_fulltext_results)
        self._search_worker.failed.connect(self._on_fulltext_failed)
        self._search_worker.interrupted.connect(self._on_fulltext_interrupted)
        self._search_worker.finished.connect(self._on_fulltext_worker_finished)
        self._search_worker.finished.connect(self._search_worker.deleteLater)
        self._search_worker.start()

    def _on_fulltext_results(self, payload: object) -> None:
        """检索完成（主线程）：把命中渲染到证据面板。"""
        if self.sender() is not self._search_worker:
            return  # 旧任务的迟到结果，已被新检索取代
        if not isinstance(payload, dict):
            self._on_fulltext_failed(_("检索结果形态异常"))
            return
        results = payload.get("results") or []
        total = int(payload.get("total", 0))
        query = str(payload.get("query", ""))
        if not results:
            self._info_label.setText(_("全文检索「{0}」：0 条命中").format(query))
            self._evidence.setPlainText(_("未找到包含「{0}」的记录。").format(query))
            return
        self._info_label.setText(
            _("全文检索「{0}」：{1} 条命中（显示前 {2} 条）").format(query, total, len(results))
        )
        self._evidence.setPlainText(_format_fulltext_results(query, total, results))

    def _on_fulltext_failed(self, message: str) -> None:
        """检索失败（主线程）：把原因如实显示，不吞。"""
        if self.sender() is not self._search_worker:
            return
        self._info_label.setText(_("全文检索失败"))
        self._evidence.setPlainText(_("全文检索失败：{0}").format(message))

    def _on_fulltext_interrupted(self) -> None:
        """检索被取消（主线程，正常终态）。"""
        if self.sender() is not self._search_worker:
            return
        self._info_label.setText(_("全文检索已取消"))

    def _on_fulltext_worker_finished(self) -> None:
        sender = self.sender()
        if sender is self._search_worker:
            self._search_worker = None

    def _cancel_fulltext_search(self) -> None:
        if self._search_worker is not None:
            self._search_worker.requestInterruption()
            self._search_worker = None

    def _clear_fulltext_results(self) -> None:
        """清空检索框后复位信息栏与面板（回到普通浏览）。"""
        self._cancel_fulltext_search()
        self._evidence.setPlainText("")
        self._show_row_count_status()

    def _open_folder(self) -> None:
        """打开结果文件夹。"""
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices

        if self._filepath and self._filepath.parent.is_dir():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._filepath.parent)))
        else:
            QMessageBox.information(self, _("提示"), _("未找到结果目录"))
