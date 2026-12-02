"""门禁的「空集不是通过」守卫：`--root` 指向空目录必须判红。

## 为什么要有这个文件

本仓的判据纪律里有一条（`AGENTS.md`「判据纪律」）：

> **「选中 0 个用例 / 命令数为 0」必须判红** —— 空集合会让所有断言恒真。

这条纪律最容易在**扫描型门禁**上翻车：它们的工作是「找出所有 X，逐条检查」，
而当扫描规则本身失效（正则改坏、AST 选择器过时、目录结构变了），
集合变成空，门禁仍打印一行 `[OK] 已检查 0 处` 并返回 0 ——
**框架给绿，判据却什么都没看**。

本文件挑两个真实踩过这个形状的门禁，把「空目录 ⇒ 必须红」变成断言：

| 门禁 | 失效方式 |
|---|---|
| `check_walk_pruning` | AST 匹配不到 `rglob` 调用 ⇒ 一处都不查 |
| `check_test_platform_defaults` | 找 helper 的规则失配 ⇒ 一个都不查 |

`check_workspace_mkdir` 早就有这道闸（它的注释写着「防空集恒真」），
本文件把同一道闸补齐到另外两个，并**用子进程真跑**（不是读源码猜）。
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]


def _run_gate(name: str, root: Path) -> tuple[int, str]:
    completed = subprocess.run(
        [sys.executable, str(_REPO / "tools" / "gates" / name), "--root", str(root)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=str(_REPO),
        env={**os.environ, "PYTHONPATH": str(_REPO / "src"), "PYTHONUTF8": "1"},
        timeout=120,
        check=False,
    )
    return completed.returncode, (completed.stdout or "") + (completed.stderr or "")


@pytest.mark.parametrize(
    "gate_name",
    ["check_walk_pruning.py", "check_test_platform_defaults.py"],
)
def test_empty_root_must_not_pass(gate_name: str, tmp_path: Path) -> None:
    """空目录 = 一处都没扫到 ⇒ 必须判红，并说明「空集」而不是报别的原因。"""
    code, output = _run_gate(gate_name, tmp_path)
    assert code != 0, f"{gate_name} 在空目录上给了绿：\n{output}"
    assert "空集" in output or "扫描" in output, f"没有说清为什么红：\n{output}"


@pytest.mark.parametrize(
    "gate_name",
    ["check_walk_pruning.py", "check_test_platform_defaults.py"],
)
def test_real_repo_still_scans_something(gate_name: str) -> None:
    """反向对照：在真仓库上必须真的扫到东西（否则上面那条会变成唯一结论）。"""
    code, output = _run_gate(gate_name, _REPO)
    assert code == 0, f"{gate_name} 在真仓库上判红了（可能是新的真缺陷）：\n{output}"
    # 输出里那个数字必须 > 0 —— 这是「真的扫到了」的唯一可读证据。
    digits = [int(token) for token in output.replace("，", " ").split() if token.isdigit()]
    assert digits and max(digits) > 0, f"没在输出里看到任何非零计数：\n{output}"
