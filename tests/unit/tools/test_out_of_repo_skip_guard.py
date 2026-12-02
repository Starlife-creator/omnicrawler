"""引用「仓库外」路径的测试必须带 skip 保护。

## 为什么（这一条是我自己踩出来的）

2026-12-03：我加的 `tests/unit/tools/test_doc_links.py` **本机绿、CI 红**。
原因是它扫到了几个**刻意指向工作区根**的链接（`../README.md`、
`../memory/MEMORY.md`、`../../user-test-runs/...`）。本机工作区里恰好有那些文件，
而 CI 只检出 `OmniCrawler/`。

当时我以为这是个例。查一遍才知道：**本仓有 12 个测试**引用
仓外路径（兄弟仓 `OmniCrawler-market/`、工作区根 `tools/`、`DIRECTORIES.md`…），
它们**全都**带了 `pytest.mark.skipif(... is_file() ...)`。

所以这条守卫把既有约定变成可执行判据：**下一个人写这种测试时，
不会再重复我那一次。**

## 判据

对 `tests/` 下每个测试文件（AST）：

1. 找出所有 `Path(__file__).resolve().parents[K]` 与类似的 `parents[K]`；
2. `K > 文件所在目录的层数` ⇒ 解析到仓库根之外；
3. 这种文件里必须有 `skipif`（否则就是一个「只在作者机器上绿」的守卫）。

★ **空集不是通过**：如果一个仓外引用都没找到，说明扫描逻辑坏了；
所以另加一条「必须找到至少 N 个」的下限断言。
"""

from __future__ import annotations

import ast
from pathlib import Path

_REPO = Path(__file__).resolve().parents[3]
_TESTS = _REPO / "tests"

#: 已知、（应当）有 skip 保护的仓外引用下限。
#: 下限而非精确值：新增这类文件不应让本守卫变红，
#: 但「一个都没找到」必须发现 —— 那说明扫描本身坏了。
_MIN_EXPECTED = 10


def _parents_indices(tree: ast.AST) -> list[int]:
    """收集 `xxx.parents[N]` 里的 N。"""
    found: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Subscript):
            continue
        value = node.value
        if not (isinstance(value, ast.Attribute) and value.attr == "parents"):
            continue
        if not isinstance(node.slice, ast.Constant) or not isinstance(node.slice.value, int):
            continue
        found.append(node.slice.value)
    return found


def _scan() -> list[tuple[str, bool]]:
    """返回 [(relpath, 是否带 skip 保护)]，只含有仓外引用的文件。"""
    rows: list[tuple[str, bool]] = []
    for path in sorted(_TESTS.rglob("test_*.py")):
        rel = path.relative_to(_REPO)
        depth = len(rel.parent.parts)
        try:
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source)
        except (OSError, SyntaxError, UnicodeError):
            continue
        if not any(index > depth for index in _parents_indices(tree)):
            continue
        # `skipif`（装饰器/模块级）与 `pytest.skip(...)`（运行时）**同等有效** ——
        # 两者都会让 CI 跳过而不是红。本伦实测：现有 12 个里有 6 个用的是
        # `pytest.skip(...)`，第一版只认 `skipif` 会把它们误报成缺陷。
        guarded = ("skipif" in source) or ("pytest.skip(" in source)
        rows.append((str(rel), guarded))
    return rows


def test_out_of_repo_tests_declare_a_skip_guard() -> None:
    """★ 引用仓外路径的测试必须 skip，否则它只在作者机器上绿。"""
    rows = _scan()
    assert len(rows) >= _MIN_EXPECTED, (
        f"只找到 {len(rows)} 个引用仓外路径的测试（应 ≥{_MIN_EXPECTED}），扫描逻辑或目录失效"
    )
    offenders = [rel for rel, guarded in rows if not guarded]
    assert not offenders, (
        "这些测试引用了仓库外的路径却没有 skip 保护：" + str(offenders)
    )


def test_parents_index_parsing_actually_works() -> None:
    """★ 自身守卫：AST 必须能从真实代码里读出 N。"""
    sample = ast.parse("X = Path(__file__).resolve().parents[3] / 'x'\nY = p.parents[0]\n")
    # ast.walk 是广度优先，顺序不保证 —— 比较前必须排序。
    assert sorted(_parents_indices(sample)) == [0, 3]
