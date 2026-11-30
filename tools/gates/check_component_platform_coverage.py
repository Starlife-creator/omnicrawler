#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""组件的 `platforms` 必须覆盖构件**实际支持**的平台 —— 只查单向是不够的。

## 为什么需要这道门（2026-11-30 实测）

既有判据（`check_component_recipes`）只查一个方向：

> 「声明了支持 macOS，就必须有 macOS 构件」——**声明 ⊆ 构件**。

它**不查**反方向：

> 「构件本来就支持 macOS，却没声明 macOS」——**构件 ⊆ 声明**。

后果不是理论问题：36 个组件里有 **17 个**是纯 Python 轮子（`py3-none-any.whl`，
在任何平台任何架构上都能装），但 `platforms` 只写了 `["linux", "windows"]`。

实测：`artifacts_for_platform(recipe, "macos")` 对这 17 个全部返回 **0 个构件**
⇒ **Mac 用户在市场上装不了这些组件**，而它们明明能跑。

## 判据

对每个 `kind=wheel-pack` 组件：

1. 若**全部**构件都是纯 Python 轮子（`-none-any.whl`），则它天然支持
   `windows / linux / macos` 三平台 —— `platforms` 缺任何一个都判红；
2. 若有平台专属轮子，则该平台必须同时出现在 `platforms` 与至少一个构件的
   `platforms` 里（这部分既有门禁已查，这里只补纯 Python 情形）。

## 边界（如实说明）

本门禁只看**声明与构件的一致性**，不判断「上游到底为哪些平台出了轮子」——
那要联网查 PyPI，不适合放进零网络的 static 集。跨平台可装性由
`components-runnable` CI 工作流真装一遍验证。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from tools.market.component_discovery import iter_component_recipes  # noqa: E402

#: 纯 Python 轮子的文件名特征（PEP 425：`<py>-none-any`）。
_PURE_SUFFIX = "-none-any.whl"

#: 纯 Python 轮子天然覆盖的三个平台。
_ALL_PLATFORMS = ("windows", "linux", "macos")


def _is_pure(artifact: dict) -> bool:
    return _PURE_SUFFIX in str(artifact.get("url") or "").lower()


def violations(recipes: list[Path]) -> list[str]:
    """返回问题列表（空 = 通过）。"""
    problems: list[str] = []
    checked = 0
    for recipe_path in recipes:
        try:
            recipe = json.loads(recipe_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            problems.append(f"{recipe_path}: 读不了配方（{exc}）")
            continue
        if not isinstance(recipe, dict):
            problems.append(f"{recipe_path}: 配方不是对象")
            continue
        kind = str(recipe.get("kind") or "wheel-pack")
        if kind != "wheel-pack":
            continue  # 纯数据 / 原生组件的平台判据不同，不在本门禁范围
        artifacts = recipe.get("artifacts") or []
        if not isinstance(artifacts, list) or not artifacts:
            problems.append(f"{recipe_path.parent.name}: 没有构件")
            continue
        checked += 1
        if not all(_is_pure(a) for a in artifacts if isinstance(a, dict)):
            continue  # 有专属轮子的情形由 check_component_recipes 负责
        declared = {str(p) for p in (recipe.get("platforms") or [])}
        missing = [p for p in _ALL_PLATFORMS if p not in declared]
        if missing:
            problems.append(
                f"{recipe_path.parent.name}: 全部构件都是纯 Python 轮子"
                f"（{_PURE_SUFFIX}），本可跑在 {list(_ALL_PLATFORMS)} 上，"
                f"但 platforms 缺 {missing} —— 这些平台的用户会被拒绝安装，"
                "而组件其实能用"
            )
    if checked == 0:
        # ★ 空集合判红：扫到 0 份配方时「没有违规」是恒真的假象。
        problems.append("没有检查任何 wheel-pack 组件配方（空集合不是通过）")
    return problems


def market_root() -> Path:
    return _ROOT.parent / "OmniCrawler-market"


def main(argv: list[str] | None = None) -> int:
    del argv
    root = market_root()
    if not root.is_dir():
        print(f"[SKIP] 没有市场 checkout：{root}")
        return 0
    recipes = iter_component_recipes(root / "components")
    problems = violations(recipes)
    if problems:
        print(f"[FAIL] 组件平台声明未覆盖构件实际支持（{len(problems)} 处）：")
        for item in problems:
            print(f"  - {item}")
        return 1
    print(f"[OK] {len(recipes)} 份组件配方的 platforms 覆盖了构件的实际支持范围")
    return 0


if __name__ == "__main__":
    sys.exit(main())
