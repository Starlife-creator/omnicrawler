#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""脚手架**不许替调用方猜** `provides` / `category`：错的默认值比没有默认值危险。

## 为什么需要这道门（2026-11-30 追查的真实链条）

用户问：「为什么组件的 provides 都被默认填成 `ocr.`？」

追下去是**三层断裂叠加**，每一层单独看都「合理」：

| 层 | 位置 | 当时的写法 |
|---|---|---|
| 1 | `gen_component_recipe.build_recipe` | `"provides": [f"ocr.{id}"]` |
| 2 | `new_component` 的 `--category` | `default="ocr"` |
| 3 | 命令行 | 没有 `--provides`，调用方**无法**指定 |

三层互相印证 —— 你按任何一条"正确使用"本工具，产出的组件都声明
`ocr.*`、都落进 `components/ocr/`。

**后果不是名字难看**：主仓 `capability_slots` 按**域前缀**建槽位，
所以每个非 OCR 组件都和真 OCR 引擎抢同一个 `ocr` 槽。CI 上内置引擎
不可用时 `slot("ocr").active()` **真的选中过** `convert-markdown`
—— 一个根本不做 OCR 的东西。

## 为什么既有门禁没能拦住

`check_component_capability_domains` 查的是**配方文件**（事前已有的），
而这条缺陷在**生成配方的那一刻**就写进去了。于是每一批新组件都要：
生成 → 门禁红 → 手工改 provides → 重算 deps.lock → 重签 → 再跑门禁。
用「事后判红」去补「源头猜错」，代价是每次都要走一遍五步返工
—— 本轮我一个人就踩了 14 次。

## 判据（AST，零网络）

1. `gen_component_recipe.build_recipe` 的字典字面量里，
   `"provides"` 的值**不得**是含字面字符串的表达式（`f"ocr.{...}"` / `["ocr.x"]`）；
   必须是纯变量引用（`list(provides)` 之类）；
2. `gen_component_recipe` 与 `new_component` 的 argparse 里，
   `--provides` 与 `--category` **不得**带字符串默认值；
3. 扫到 0 个目标判红（空集合不是通过）。

## 边界（如实说明）

它证明的是「脚手架里没有硬编码的能力域 / 分类默认值」，
**不证明**运行时行为正确 —— 那由 `check_component_capability_domains`
（查产物）与 `tests/unit/tools/test_component_provides_defaults.py`
（查行为）共同覆盖。三者是**不同层**的判据，缺一层就重演这条事故。
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]

#: 受检的脚手架脚本（相对仓库根）。
_SCAFFOLDS: tuple[str, ...] = (
    "tools/market/gen_component_recipe.py",
    "tools/market/new_component.py",
)

#: 不接受字符串默认值的关键参数。
_FORBIDDEN_DEFAULTS: tuple[str, ...] = ("--provides", "--category")


def _literal_strings(node: ast.AST) -> list[str]:
    """收集表达式里出现的所有字符串字面量（含 f-string 的常量片段）。"""
    found: list[str] = []
    for child in ast.walk(node):
        if isinstance(child, ast.Constant) and isinstance(child.value, str):
            found.append(child.value)
    return found


def _check_provides_literal(source: str, label: str) -> list[str]:
    """`build_recipe` 里 `"provides"` 的值不许含字面能力名。"""
    problems: list[str] = []
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Dict):
            continue
        for key, value in zip(node.keys, node.values, strict=True):
            if not (isinstance(key, ast.Constant) and key.value == "provides"):
                continue
            literals = _literal_strings(value)
            if literals:
                problems.append(
                    f"{label}: build_recipe 的 provides 含硬编码字符串 {literals} —— "
                    "脚手架不许替调用方猜能力域（历史默认值 ocr.<id> 坑了 30 个组件）"
                )
    return problems


def _check_argparse_defaults(source: str, label: str) -> list[str]:
    """`--provides` / `--category` 不许带字符串默认值。"""
    problems: list[str] = []
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (isinstance(func, ast.Attribute) and func.attr == "add_argument"):
            continue
        option_strings = [
            arg.value
            for arg in node.args
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str)
        ]
        hit = [opt for opt in option_strings if opt in _FORBIDDEN_DEFAULTS]
        if not hit:
            continue
        for keyword in node.keywords:
            if keyword.arg != "default":
                continue
            if isinstance(keyword.value, ast.Constant) and isinstance(keyword.value.value, str):
                problems.append(
                    f"{label}: {hit[0]} 带着字符串默认值 "
                    f"{keyword.value.value!r} —— 默认值会把「没想清楚」变成「悄悄写错」，"
                    "应当 required=True 或 default=[]（列表型参数为空时另行校验）"
                )
    return problems


def violations(sources: dict[str, str]) -> list[str]:
    """返回问题列表（空 = 通过）。`sources` 是 {相对路径: 源码文本}。"""
    problems: list[str] = []
    checked = 0
    for label, source in sources.items():
        try:
            ast.parse(source)
        except SyntaxError as exc:
            problems.append(f"{label}: 语法错误（{exc}）")
            continue
        checked += 1
        problems.extend(_check_provides_literal(source, label))
        problems.extend(_check_argparse_defaults(source, label))
    if checked == 0:
        # ★ 空集合判红：扫到 0 个脚本时「没有违规」是恒真的假象。
        problems.append("没有检查任何脚手架脚本（空集合不是通过）")
    return problems


def _load_sources() -> dict[str, str]:
    sources: dict[str, str] = {}
    for rel in _SCAFFOLDS:
        path = _ROOT / rel
        if not path.is_file():
            continue
        sources[rel] = path.read_text(encoding="utf-8")
    return sources


def main(argv: list[str] | None = None) -> int:
    del argv
    sources = _load_sources()
    if not sources:
        print(f"[FAIL] 一个脚手架脚本都没找到（期望 {list(_SCAFFOLDS)}）")
        return 1
    problems = violations(sources)
    if problems:
        print(f"[FAIL] 脚手架在猜组件能力域（{len(problems)} 处）：")
        for item in problems:
            print(f"  - {item}")
        return 1
    print(f"[OK] {len(sources)} 个脚手架脚本都不猜 provides / category")
    return 0


if __name__ == "__main__":
    sys.exit(main())
