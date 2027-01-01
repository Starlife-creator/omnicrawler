"""结果质量可视化（V1：主路径用 QtCharts，进度条保留为降级路径）。

字段非空率以**水平条形图**呈现（`widgets/charts.BarChart`）；环境缺 QtCharts 时
自动回退到原来的进度条视图，并给出可行动的安装提示 —— 两条路径都保留，
所以"补齐可视化"不会把没有 QtCharts 的环境变成不可用。

所有 CSV 读取仍通过 `CsvLoadWorker` 在后台线程执行（§11.2 约束：数据经后台
worker 加载），UI 线程只做渲染。图表颜色走 `VisualTokens` 语义令牌。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

from PySide6.QtCore import QEasingCurve, QPropertyAnimation, Qt, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QGraphicsOpacityEffect,
    QLabel,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..core.workers import CsvLoadWorker
from ..design_system import ThemeManager
from ..i18n import _
from ..widgets.charts import BarChart, chart_unavailable_hint, charts_available


class ChartView(QWidget):
    """Show sampled field completeness as accessible native progress bars.

    通过 CsvLoadWorker（统一 BackgroundWorker 模式）异步加载 CSV，加载期间显示进度提示。
    可重复调用 load_csv，旧任务会被自动清理。
    """

    bucket_selected = Signal(str, object)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAccessibleName(_("字段完整度图表"))
        self._layout = QVBoxLayout(self)
        self._summary = QLabel(_("尚未加载结果统计"))
        self._summary.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._summary.setObjectName("muted")
        self._layout.addWidget(self._summary)

        # 异步加载进度条（不确定模式）
        self._loading_bar = QProgressBar()
        self._loading_bar.setRange(0, 0)  # 不确定模式
        self._loading_bar.setTextVisible(False)
        self._loading_bar.setVisible(False)
        self._loading_bar.setMaximumHeight(4)
        self._layout.addWidget(self._loading_bar)

        # V1：主路径的图表（排序类数据 → 水平条形图）
        self._chart = BarChart(horizontal=True)
        self._chart.setVisible(False)
        self._layout.addWidget(self._chart)

        # 缺 QtCharts 时的可行动提示（只在降级路径上显示）
        self._charts_hint = QLabel("")
        self._charts_hint.setWordWrap(True)
        self._charts_hint.setObjectName("muted")
        self._charts_hint.setAccessibleName(_("图表不可用提示"))
        self._charts_hint.setVisible(False)
        self._layout.addWidget(self._charts_hint)

        self._bars: list[tuple[QLabel, QProgressBar]] = []
        self._worker: CsvLoadWorker | None = None
        self._filepath: Path | None = None
        self._showing_data = False
        self._live_table: Any = None
        self._live_field: str | None = None
        self._live_filters: dict[str, Any] = {}
        self._live_labels: tuple[str, ...] = ()
        self._live_values: list[Any] = []
        self._live_counts: dict[str, int] = {}
        self._live_tokens: dict[str, str | None] = {}
        self._live_token: str | None = None
        self._live_picker = QComboBox(self)
        self._live_picker.setAccessibleName(_("实时图表类别"))
        self._live_picker.setVisible(False)
        self._layout.addWidget(self._live_picker)
        self._live_freeze = QPushButton(_("冻结所选类别"), self)
        self._live_freeze.setAccessibleName(_("冻结图表所选类别的成员"))
        self._live_freeze.setVisible(False)
        self._layout.addWidget(self._live_freeze)
        self._live_picker.activated.connect(self._on_live_picker)
        self._live_freeze.clicked.connect(self._freeze_selected_live)
        self.setVisible(False)

    # ------------------------------------------------------------------
    # 公共 API
    # ------------------------------------------------------------------

    @property
    def current_path(self) -> Path | None:
        """当前已加载的 CSV 路径（无则 None）。

        主窗口刷新结果页时需要它。此前直接读私有 `_filepath`，属跨对象访问私有状态
        （audit-20260805 §A-34）。
        """
        return self._filepath

    @property
    def live_selection_token(self) -> str | None:
        return self._live_token

    def load_live_groups(self, table: Any, field: str, *, filters: dict[str, Any] | None = None,
                         limit: int = 8) -> dict[str, Any]:
        """Render a live-table distribution without materializing all members."""
        if self._worker is not None and self._worker.isRunning():
            self._worker.requestInterruption()
            self._worker.quit()
            self._worker.wait(2000)
        self._worker = None
        groups = table.group_counts(field, filters=filters, limit=limit)
        self._remove_bars()
        self._loading_bar.setVisible(False)
        self._live_table = table
        self._live_field = field
        self._live_filters = dict(filters or {})
        self._live_labels = tuple(str(item["value"]) for item in groups["groups"])
        self._live_values = [item["value"] for item in groups["groups"]]
        self._live_counts = {label: int(item["count"]) for label, item in zip(self._live_labels, groups["groups"], strict=True)}
        self._live_tokens = {}
        self._live_token = None
        self._live_picker.clear()
        self._live_picker.setVisible(bool(self._live_labels))
        self._live_freeze.setVisible(bool(self._live_labels))
        if not self._live_labels:
            self._set_summary(_("结果文件为空"))
            self.setVisible(True)
            return cast(dict[str, Any], groups)
        for index, label in enumerate(self._live_labels):
            self._live_picker.addItem(label)
            if self._live_counts[label] > 1000:
                self._live_tokens[label] = None
                continue
            frozen = table.freeze(
                as_of=groups.get("as_of", groups["watermark"]),
                filters={**self._live_filters, field: self._live_values[index]}, page_size=1000,
            )
            self._live_tokens[label] = frozen["token"]
        pairs = [(label, float(self._live_counts[label])) for label in self._live_labels]
        self._set_summary(_("实时字段分布：{0} 类，{1} 条").format(len(pairs), groups["total"]))
        if charts_available():
            self._chart.set_data(pairs, value_suffix=_(" 条"))
            self._chart.setVisible(True)
        else:
            top = max(value for _, value in pairs)
            self._render_progress_bars([(label, round(value * 100 / max(1.0, top))) for label, value in pairs])
            self._charts_hint.setText(chart_unavailable_hint())
            self._charts_hint.setVisible(True)
        self.setVisible(True)
        self._showing_data = True
        return cast(dict[str, Any], groups)

    def select_category(self, label: str) -> dict[str, Any]:
        """Freeze the members of one rendered chart category at the current watermark."""
        if self._live_table is None or self._live_field is None:
            raise ValueError("尚未加载实时图表分组")
        if label not in self._live_labels:
            raise ValueError("类别不在当前图表中")
        token = self._live_tokens.get(label)
        if token is None:
            raise ValueError("图表类别成员超过冻结上限，请先缩小筛选")
        selection = self._live_table.resolve(token)
        self._live_token = token
        self.bucket_selected.emit(label, selection)
        return cast(dict[str, Any], selection)

    def _on_live_picker(self, _index: int) -> None:
        label = self._live_picker.currentText()
        if label:
            self._live_freeze.setEnabled(bool(label))

    def _freeze_selected_live(self) -> None:
        label = self._live_picker.currentText()
        if label:
            self.select_category(label)

    def _clear_live_controls(self) -> None:
        self._live_table = None
        self._live_field = None
        self._live_filters = {}
        self._live_labels = ()
        self._live_values = []
        self._live_counts = {}
        self._live_tokens = {}
        self._live_token = None
        self._live_picker.clear()
        self._live_picker.setVisible(False)
        self._live_freeze.setVisible(False)

    def load_csv(self, path: Path, *, sample_limit: int = 50_000) -> bool:
        """异步加载 CSV 文件并绘制字段完整率条形图。

        保持原同步签名的兼容入口：立即返回 True 表示已派发加载任务。
        真正的结果通过 ``finished_loading`` 信号回到主线程后渲染。
        """
        path = Path(path)
        self._clear_live_controls()
        if not path.is_file():
            self.clear()
            return False

        self._filepath = path

        # 取消尚未完成的旧任务，避免竞态覆盖最新结果
        if self._worker is not None and self._worker.isRunning():
            self._worker.requestInterruption()
            self._worker.quit()
            self._worker.wait(2000)

        # 进入加载态
        self._remove_bars()
        self._loading_bar.setVisible(True)
        self._set_summary(_("正在加载结果统计…"))
        self._showing_data = False
        self.setVisible(True)

        self._worker = CsvLoadWorker(path, sample_limit=sample_limit, parent=self)
        self._worker.finished_loading.connect(self._on_loaded)
        self._worker.failed.connect(self._on_failed)
        self._worker.interrupted.connect(self._on_interrupted)
        # 线程结束时自动清理引用
        self._worker.finished.connect(self._on_worker_finished)
        self._worker.start()
        return True

    def clear(self) -> None:
        """清空图表并回到初始状态。"""
        self._clear_live_controls()
        if self._worker is not None:
            self._worker.requestInterruption()
        self._worker = None
        self._remove_bars()
        self._loading_bar.setVisible(False)
        self._set_summary(_("尚未加载结果统计"))
        self._filepath = None
        self._showing_data = False
        self.setVisible(False)

    # ------------------------------------------------------------------
    # 异步回调（在主线程执行）
    # ------------------------------------------------------------------

    def _on_loaded(
        self, headers: list, sample_rows: list, present: dict, total_rows: int,
    ) -> None:
        """CSV 加载完成回调。"""
        self._clear_live_controls()
        if self.sender() is not self._worker:
            return
        self._loading_bar.setVisible(False)

        rows = total_rows
        if not headers or rows == 0:
            self._set_summary(_("结果文件为空"))
            self.setVisible(False)
            self._showing_data = False
            return

        sampled = rows > len(sample_rows)
        suffix = _("（抽样）") if sampled else ""
        self._set_summary(
            _("字段完整率：{0} 行，{1} 列{2}").format(rows, len(headers), suffix)
        )

        # 选取完整率最低的 8 个字段展示（最需要关注的排前面）
        ranking = sorted(
            headers,
            key=lambda name: (present.get(name, 0) / max(1, rows), name),
        )[:8]
        pairs = [
            (str(name), round(present.get(name, 0) * 100 / max(1, rows))) for name in ranking
        ]
        if charts_available():
            self._chart.set_data(pairs, value_suffix="%", value_max=100)
            self._chart.setVisible(True)
        else:
            # 降级路径：保留原有的进度条视图，并说清"缺什么、怎么装"
            self._render_progress_bars(pairs)
            self._charts_hint.setText(chart_unavailable_hint())
            self._charts_hint.setVisible(True)
        self.setVisible(True)
        if not self._showing_data:
            self._fade_in_widget(self)
            self._showing_data = True

    def _render_progress_bars(self, pairs: list[tuple[str, int]]) -> None:
        """降级路径：字段非空率以原生进度条呈现（缺 QtCharts 时使用）。"""
        for name, percentage in pairs:
            label = QLabel(name)
            bar = QProgressBar()
            bar.setRange(0, 100)
            bar.setValue(percentage)
            bar.setFormat(_("%p% 非空"))
            self._layout.addWidget(label)
            self._layout.addWidget(bar)
            self._bars.append((label, bar))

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

    def _set_summary(self, text: str, *, error: bool = False) -> None:
        """统一设置摘要区文案。

        错误态用危险色与「空/未加载」区分——此前四态（加载中/未加载/为空/失败）共用同一种
        灰色小字，「加载失败」会被读成「没有数据」，违反「错误不伪装成没数据」（§1.2）。
        """
        self._summary.setText(text)
        if error:
            self._summary.setStyleSheet(f"color: {ThemeManager.instance().tokens.danger};")
        else:
            self._summary.setStyleSheet("")


    def _on_failed(self, message: str) -> None:
        """CSV 加载失败回调。"""
        if self.sender() is not self._worker:
            return
        self._loading_bar.setVisible(False)
        self._remove_bars()
        self._set_summary(_("加载失败：{0}").format(message), error=True)

    def _on_interrupted(self) -> None:
        """任务被取消：复位进行中状态（不改变已渲染的图表）。"""
        if self.sender() is not self._worker:
            return  # 旧任务迟到的取消信号，已被新任务取代
        self._loading_bar.setVisible(False)
        self._set_summary(_("加载已取消"))
        self.setVisible(True)

    def _on_worker_finished(self) -> None:
        """线程结束后清理引用。"""
        sender = self.sender()
        if sender is self._worker:
            self._worker = None

    # ------------------------------------------------------------------
    # 内部辅助
    # ------------------------------------------------------------------

    def _remove_bars(self) -> None:
        """清掉**两条路径**的产物（图表与进度条），避免切换时残留。"""
        for label, bar in self._bars:
            self._layout.removeWidget(label)
            self._layout.removeWidget(bar)
            label.deleteLater()
            bar.deleteLater()
        self._bars.clear()
        self._chart.clear()
        self._chart.setVisible(False)
        self._charts_hint.setVisible(False)
        self._charts_hint.setText("")
