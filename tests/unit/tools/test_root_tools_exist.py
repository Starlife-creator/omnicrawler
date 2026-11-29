"""工作区根目录 `tools/` 里被文档承诺的脚本必须真的存在。

## 为什么需要

`DIRECTORIES.md` 曾有整整一段时间写着根目录 `tools/` 负责
「目录地图校验、**临时产物清理**」，而那里**只有** `check_workspace_map.py`
—— 一个被承诺、却不存在的工具。用户读了文档去找，找不到，也不会有人说
「这里少了个工具」。

这类缺陷的形状是：**文档是唯一真源，而没有人校验它**。同样的形状在本会话
出现过多次（`tuning.live_*`、`ai.fallback`、`browser.kernel_family`）——
只是那些是「代码声明了没实现」，这里是「文档声明了没实现」。

## 判据

从 `DIRECTORIES.md` 的 `tools/` 那一行里抽出所有反引号包裹的
`*.py` 文件名，逐个断言它存在于 `tools/`。
抽不到任何名字也要判红（空集合会让断言恒真）。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[4]  # 工作区根
_DOC = _ROOT / "DIRECTORIES.md"
_TOOLS = _ROOT / "tools"

#: 工作区根**不在任何 git 仓库里**，CI 克隆的树里根本没有
#: 它，也没有 DIRECTORIES.md。与仓内其他依赖兄弟仓的用例同一处理：
#: 路径不存在就 skip，而不是把「本机工作区才有」的前提变成 CI 的红。
pytestmark = pytest.mark.skipif(
    not (_TOOLS.is_dir() and _DOC.is_file()),
    reason="需要工作区根的 tools/ 与 DIRECTORIES.md（不在任何 git 仓库里）",
)


def _promised_tool_scripts() -> list[str]:
    text = _DOC.read_text(encoding="utf-8")
    for line in text.splitlines():
        if line.startswith("|") and "`tools/`" in line:
            return sorted(set(re.findall(r"`([A-Za-z0-9_]+\.py)`", line)))
    return []


def test_tools_row_exists() -> None:
    assert _promised_tool_scripts(), "DIRECTORIES.md 里找不到 tools/ 那一行的脚本名（解析失败或被删）"


def test_every_promised_tool_exists() -> None:
    """★ 核心判据：文档承诺的脚本必须真的在 tools/ 里。"""
    missing = [name for name in _promised_tool_scripts() if not (_TOOLS / name).is_file()]
    assert not missing, f"DIRECTORIES.md 承诺了这些脚本，但 tools/ 里没有: {missing}"


def test_no_undocumented_tool_scripts() -> None:
    """反向：tools/ 里的每个 .py 都应该在那一行里被提到。"""
    promised = set(_promised_tool_scripts())
    actual = {path.name for path in _TOOLS.glob("*.py")}
    undocumented = sorted(actual - promised)
    assert not undocumented, (
        f"tools/ 里这些脚本没在 DIRECTORIES.md 的 tools/ 行里说明: {undocumented}"
    )
