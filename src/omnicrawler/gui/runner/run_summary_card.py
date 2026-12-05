"""运行摘要卡 widget：把 run_summary 的四行渲染成一块可读的面板。

* 固定四行（拿到 / 漏了 / 被拒 / 节奏），级别用设计令牌着色；
* 不新增页面（不动导航行号），挂在「运行与历史」页日志控制台上方；
* 无障碍名必设（GUI 约定门禁按类判）。
"""

from __future__ import annotations

from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget

from ..design_system import ThemeManager, scaled_font_px
from ..i18n import _


class RunSummaryCard(QWidget):
    """四行运行摘要（拿到 / 漏了 / 被拒 / 节奏）。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAccessibleName(_("运行摘要"))
        self.setObjectName("runSummaryCard")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 4, 6, 4)
        layout.setSpacing(2)
        self._labels: list[QLabel] = []
        for index in range(4):
            label = QLabel("")
            label.setWordWrap(True)
            label.setAccessibleName(_("运行摘要第 {0} 行").format(index + 1))
            layout.addWidget(label)
            self._labels.append(label)
        ThemeManager.instance().theme_changed.connect(self._apply_token_style)
        self._apply_token_style()
        self.hide()

    def _apply_token_style(self, *_args: object) -> None:
        tokens = ThemeManager.instance().tokens
        self.setStyleSheet(
            f"QWidget#runSummaryCard {{ background-color: {tokens.code_bg};"
            f" border: 1px solid {tokens.code_border};"
            f" border-radius: 6px; }}"
            f" QLabel {{ font-size: {scaled_font_px('small')}px; }}"
        )

    def show_rows(self, rows: list[tuple[str, str]]) -> None:
        """填四行；行数不足或超出时以实际行数为准（空输入则清空并隐藏）。"""
        if not rows:
            self.clear_summary()
            return
        for label, (text, level) in zip(self._labels, rows, strict=False):
            label.setText(text)
            label.setProperty("level", level)
        self.show()

    def clear_summary(self) -> None:
        for label in self._labels:
            label.setText("")
        self.hide()

    @property
    def lines(self) -> list[str]:
        """当前四行的文本（供测试与导出读取）。"""
        return [label.text() for label in self._labels]
