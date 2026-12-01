"""基础容器、焦点环、滚动条、代码区与状态空态 QSS。"""

from __future__ import annotations

from typing import Any


def render(
    tokens: Any,
    *,
    scale: int,
    RADIUS: dict[str, int],
    SPACING: dict[str, int],
    FONT_FAMILY_UI: str,
    FONT_FAMILY_MONO: str,
    scaled_font_px: Any,
    scaled_padding_px: Any,
) -> str:
    return f"""
    /* === 基础容器（Swiss Botanical Engineering 精密墨绿工作台） === */
    QMainWindow, QDialog, QWidget {{
        background-color: {tokens.canvas}; color: {tokens.text};
        font-family: {FONT_FAMILY_UI};
        font-size: {scaled_font_px("body", scale=scale)}px;
    }}
    QLabel, QRadioButton, QCheckBox {{ background: transparent; }}
    QLabel#muted, QLabel[role="muted"] {{ color: {tokens.muted}; }}

    /* === 页面标题层级（**全局唯一真源**）===
       2026-12-01 实测缺陷：``pageTitle`` / ``sectionSubtitle`` 这两个 objectName
       被 login_session / market / scene_panel / component_manager / template_market /
       identity_dialog / professional_review 等**十余处**使用，但样式只在
       ``task_canvas.py`` 的**页面局部**样式表里定义过。

       后果：除任务画布外的每一页，标题都退化成正文 14px —— 用户看到的就是
       「页面标题和正文一样大、整页挤在一起」（2026-12-01 便携包实测反馈）。
       局部样式表不会外溢到兄弟页面，所以这不是「某一页没写」，是**层级规则缺位**。

       放在这里而不是逐页补：同名 objectName 必须对应同一层级，否则下次新增
       页面还会再漏一次 —— 这与 ``scaled_font_px`` 作为字号唯一入口是同一条纪律。 */
    QLabel#pageTitle {{
        font-size: {scaled_font_px("heading", scale=scale)}px;
        font-weight: 700;
        color: {tokens.text};
    }}
    QLabel#sectionTitle {{
        font-size: {scaled_font_px("subtitle", scale=scale)}px;
        font-weight: 600;
        color: {tokens.text};
    }}
    QLabel#sectionSubtitle {{
        font-size: {scaled_font_px("subtitle", scale=scale)}px;
        font-weight: 600;
        color: {tokens.text};
    }}
    /* === 次级文本与详情标题（同一批缺位的层级规则）===
       2026-12-01 补：``mutedLabel`` / ``detailTitle`` 与上面的 ``pageTitle`` 是
       **同一次缺陷的残留**——它们被 4~7 个页面使用，却只在
       ``market.py`` / ``template_market.py`` / ``professional_review.py``
       的**页面局部**样式表里定义过。

       实测（offscreen 渲染真实控件）：没有局部规则时
       ``QLabel#mutedLabel`` = 14px / #11241e（正文色），有规则时 = 12px / #566b63。
       也就是说 ``component_manager`` / ``market_home`` / ``dependency_center`` /
       ``identity_welcome`` 四页里的辅助说明文字**全部是正文大小、正文颜色**——
       既没有「次要」的视觉层级，也把本就紧张的行高再撑大一圈。

       同一 objectName 必须对应同一层级。局部样式表不会外溢到兄弟页面，
       所以修法只能是**在这里定义一次**，并把各页面的副本删掉。 */
    QLabel#mutedLabel {{
        font-size: {scaled_font_px("small", scale=scale)}px;
        color: {tokens.muted};
    }}
    QLabel#detailTitle {{
        font-size: {scaled_font_px("title", scale=scale)}px;
        font-weight: 600;
        color: {tokens.text};
    }}

    /* === 全局焦点可视化（§A-18）===
       只用 Qt **实现**的伪状态与属性：`:focus-visible` 与 `outline` / `outline-offset`
       都不被 Qt 支持，原先这一整块是死规则 —— 键盘用户因此看不到焦点。
       改法：按控件类别用 `:focus`，并以「边框 +1px ⇒ 内边距 −1px」加粗焦点框，
       **保证控件外框尺寸不变**（否则聚焦瞬间内容会跳 1px，见 §A-31）。 */
    QListWidget:focus, QTreeWidget:focus, QTableWidget:focus, QTableView:focus,
    QTextEdit:focus, QPlainTextEdit:focus {{
        border-color: {tokens.border_strong};
    }}
    QTabBar::tab:focus {{ border-color: {tokens.border_strong}; color: {tokens.primary}; }}

    /* === 极简圆角滚动条（6px 滑块） === */
    QScrollBar:vertical {{
        background: transparent; width: 8px; margin: 2px 1px;
    }}
    QScrollBar::handle:vertical {{
        background: {tokens.border}; border-radius: 3px; min-height: 32px;
    }}
    QScrollBar::handle:vertical:hover {{ background: {tokens.border_strong}; }}
    QScrollBar::handle:vertical:pressed {{ background: {tokens.primary}; }}
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
    QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: transparent; }}
    QScrollBar:horizontal {{
        background: transparent; height: 8px; margin: 1px 2px;
    }}
    QScrollBar::handle:horizontal {{
        background: {tokens.border}; border-radius: 3px; min-width: 32px;
    }}
    QScrollBar::handle:horizontal:hover {{ background: {tokens.border_strong}; }}
    QScrollBar::handle:horizontal:pressed {{ background: {tokens.primary}; }}
    QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{ width: 0; }}
    QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {{ background: transparent; }}

    /* === 代码编辑器（跟随主题） === */
    QPlainTextEdit[codeEditor="true"] {{
        background: {tokens.code_bg}; color: {tokens.code_fg};
        border: 1px solid {tokens.code_border}; border-radius: {RADIUS["md"]}px;
        font-family: {FONT_FAMILY_MONO}; font-size: {scaled_font_px("small", scale=scale)}px;
        selection-background-color: {tokens.primary};
    }}

    /* === 状态标签（通过 role 属性控制） === */
    QLabel[status="success"], QLabel[status="ok"] {{ color: {tokens.success}; }}
    QLabel[status="warning"] {{ color: {tokens.warning}; background: {tokens.warning_bg}; }}
    QLabel[status="danger"] {{ color: {tokens.danger}; }}
    QLabel[status="muted"] {{ color: {tokens.muted}; }}
    QLabel[status="info"] {{ color: {tokens.info}; }}

    /* === 高级规则摘要条 / 结果字段完整度摘要条 === */
    QLabel#advancedSummary {{
        background: {tokens.warning_bg}; color: {tokens.warning};
        border-bottom: 1px solid {tokens.border}; padding: 8px 14px;
        border-radius: 0; font-weight: 500;
    }}
    QLabel#completenessSummary {{
        border: 1px solid {tokens.border};
        border-left: 4px solid {tokens.border_strong};
        border-radius: {RADIUS["md"]}px;
        padding: 6px 12px; font-size: {scaled_font_px("small", scale=scale)}px;
        background: {tokens.surface}; font-weight: 500;
    }}
    QLabel#completenessSummary[status="success"], QLabel#completenessSummary[status="ok"] {{
        color: {tokens.success}; background: {tokens.success_bg};
        border-color: {tokens.border}; border-left: 4px solid {tokens.success};
    }}
    QLabel#completenessSummary[status="warning"] {{
        color: {tokens.warning}; background: {tokens.warning_bg};
        border-color: {tokens.border}; border-left: 4px solid {tokens.warning};
    }}
    QLabel#completenessSummary[status="danger"] {{
        color: {tokens.danger}; background: {tokens.danger_bg};
        border-color: {tokens.border}; border-left: 4px solid {tokens.danger};
    }}
    QLabel#completenessSummary[status="muted"] {{
        color: {tokens.muted}; background: {tokens.nav};
        border-color: {tokens.border}; border-left: 4px solid {tokens.border_strong};
    }}

    /* === 占位符提示 === */
    QLabel#placeholderHint {{ color: {tokens.danger}; font-size: {scaled_font_px("caption", scale=scale)}px; }}

    /* === 空状态容器 === */
    QFrame[emptyState="true"] {{
        background: transparent; border: 2px dashed {tokens.border};
        border-radius: {RADIUS["lg"]}px; padding: {SPACING["xl"]}px;
    }}
    """
