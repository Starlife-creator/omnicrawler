"""四类下载通道的说明必须真的出现在用户能看到的界面上。

``download_channels.py`` 是「通道有哪几条、各带什么完整性保证」的声明式真源，
文档 ``docs/MARKET_ECOSYSTEM.md`` 也承诺了「源与下载镜像设置」统一管理它们 ——
但这份数据此前**零 GUI 消费方**，用户能换源却看不到任何说明。

## 判据为什么是 AST

构造真 ``MarketSourcesDialog`` 需要 ``QApplication`` + 配置路径 + 命令层，
且历史上真窗口会让 GUI 单测挂住。这里要证明的是「视图里**调用了**那个真源」，
不是「那个函数算得对」（后者由 ``test_download_channels.py`` 负责）。
``test_form_feedback_wiring.py`` 因为把 import 也当调用而变成假守卫，
这里只数 ``Call`` 节点。
"""

from __future__ import annotations

import ast
from pathlib import Path

_DIALOG = (
    Path(__file__).resolve().parents[3]
    / "src" / "omnicrawler" / "gui" / "views" / "market_sources_dialog.py"
)


def _called_names() -> set[str]:
    tree = ast.parse(_DIALOG.read_text(encoding="utf-8"), filename=str(_DIALOG))
    called: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name):
                called.add(func.id)
            elif isinstance(func, ast.Attribute):
                called.add(func.attr)
    return called


def test_sources_dialog_renders_channel_declarations() -> None:
    called = _called_names()
    assert "describe_channels" in called, "下载通道说明必须由 describe_channels() 提供（单一真源）"
    assert "OFFICIAL_VS_MIRROR_NOTES" in {
        n.id for node in ast.walk(ast.parse(_DIALOG.read_text(encoding="utf-8")))
        if isinstance(node, ast.Name) for n in [node]
    }, "官方站 vs 镜像站的差异说明必须被引用"


def test_channel_data_is_not_duplicated_in_the_view() -> None:
    """视图里不得重写通道知识（否则会出现第二份真源）。"""
    text = _DIALOG.read_text(encoding="utf-8")
    for marker in ("tuna.tsinghua", "model_download", "haiku"):
        assert marker not in text, f"通道端点 {marker!r} 不该在这里硬编码"
