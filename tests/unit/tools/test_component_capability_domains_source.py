"""OCR 引擎 id 集合必须有**单一真源**，且跨仓副本不得漂移。

## 背景

`ocr.` 这个判断曾经在三处各写一份：

| 位置 | 用途 | 能否 import 主仓 |
|---|---|---|
| `tools/market/component_capability_domains.py` | 单一真源 | —— |
| `tools/gates/check_component_capability_domains.py` | 主仓门禁 | 能 |
| `tools/market/new_component.py` | 脚手架前置校验 | 能 |
| `OmniCrawler-market/tools/check_component_recipes.py` | 市场发布门禁 | **不能**（CI 只 checkout 市场仓） |

主仓内部两处**必须** import 单一真源 —— 否则「改了门禁忘了脚手架」会让
脚手架重新产出占错域的组件，而门禁只在事后报红。本仓因「同一判据写两遍」
踩过多次（i18n 覆盖率、权限白名单、schema 派生白名单）。

市场仓那份**必须**保持内联（跨仓隔离），由
`tools/gates/check_cross_repo_copies.py` 的结构比对守着。

## 判据

1. 门禁与脚手架**不**再各自定义 `_OCR_COMPONENT_IDS` / 字面量集合；
2. 单一真源的集合与市场仓内联副本**逐项相等**（若市场仓存在）。
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
_MARKET = _ROOT.parent / "OmniCrawler-market"

from tools.market.component_capability_domains import (  # noqa: E402
    OCR_COMPONENT_IDS,
    is_ocr_engine,
    is_reserved_capability,
    violation,
)


def test_single_source_has_expected_engines() -> None:
    """集合内容本身是对的（防止有人把它清空后「全部通过」）。"""
    assert OCR_COMPONENT_IDS == frozenset(
        {"ocr-paddle", "ocr-rapidocr", "ocr-easyocr", "ocr-doctr"}
    )


def test_reserved_prefix_predicate() -> None:
    assert is_reserved_capability("ocr.paddle")
    assert is_reserved_capability("  OCR.Paddle  ")  # 大小写与空格都归一一遍
    assert not is_reserved_capability("convert.table")
    assert not is_reserved_capability("")


def test_violation_matrix() -> None:
    """四象限全覆盖：真引擎/非引擎 × ocr./非 ocr.。"""
    assert violation("ocr-paddle", "ocr.paddle") is None
    assert violation("convert-markdown", "convert.markdown") is None
    problem = violation("convert-markdown", "ocr.convert-markdown")
    assert problem and "保留前缀" in problem
    assert violation("tesseract-chi-sim", "text.ocr-language-chi-sim") is None
    assert violation("tesseract-chi-sim", "ocr.tesseract")

    assert is_ocr_engine("ocr-doctr")
    assert not is_ocr_engine("tesseract-chi-sim")
    assert not is_ocr_engine("format-table")


def _defines_ocr_ids_literal(path: Path) -> bool:
    """该文件是否**自己定义**了一份 OCR id 字面量集合（=没走单一真源）。"""
    text = path.read_text(encoding="utf-8")
    tree = ast.parse(text)
    for node in ast.walk(tree):
        # 形如 _OCR_COMPONENT_IDS = frozenset({...}) 或 {...}
        targets: list[str] = []
        if isinstance(node, ast.Assign):
            targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            targets = [node.target.id]
        if not any("OCR_COMPONENT_IDS" in name for name in targets):
            continue
        literals = [
            child.value
            for child in ast.walk(node)
            if isinstance(child, ast.Constant) and isinstance(child.value, str)
            and child.value.startswith("ocr-")
        ]
        if literals:
            return True
    return False


@pytest.mark.parametrize(
    "relative",
    [
        "tools/gates/check_component_capability_domains.py",
        "tools/market/new_component.py",
    ],
)
def test_main_repo_consumers_use_the_single_source(relative: str) -> None:
    """主仓这两个消费者**不许**再自带一份字面量集合。

    反向断言：把 `_OCR_COMPONENT_IDS = frozenset({...})` 加回去 ⇒ 本测试红。
    """
    path = _ROOT / relative
    assert path.is_file(), path
    assert not _defines_ocr_ids_literal(path), (
        f"{relative} 自己定义了一份 OCR id 集合 —— 应当 import "
        "tools.market.component_capability_domains"
    )


def test_market_copy_matches_the_single_source() -> None:
    """跨仓内联副本（市场仓）必须与单一真源**逐项相等**。

    市场仓不能 import 主仓代码，所以那里保留内联是设计如此；
    但集合内容必须一致，否则「主仓绿、市场仓红」。
    """
    market_file = _MARKET / "tools" / "check_component_recipes.py"
    if not market_file.is_file():
        pytest.skip("没有市场 checkout")
    text = market_file.read_text(encoding="utf-8")
    block = re.search(
        r"_OCR_COMPONENT_IDS\s*=\s*frozenset\(\s*\{(.*?)\}\)", text, re.S
    )
    assert block, "市场仓副本里找不到 _OCR_COMPONENT_IDS 定义（判据被删了？）"
    names = set(re.findall(r'"([^"]+)"', block.group(1)))
    assert names == set(OCR_COMPONENT_IDS), (
        f"市场仓副本与主仓单一真源不一致："
        f"只在市场仓={sorted(names - set(OCR_COMPONENT_IDS))}，"
        f"只在主仓={sorted(set(OCR_COMPONENT_IDS) - names)}"
    )
