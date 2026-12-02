"""`DISTRIBUTED.md` 对 Redis frontier 的描述必须与实现一致。

## 为什么

`docs/DISTRIBUTED.md` §Redis frontier 写着：

> 实现提供**去重入队、claim/ack/fail** 和带租约的 acquire/release lock。

而 `runtime/redis_frontier.RedisFrontier` 的公开方法是：

    push / pop / size / acquire_lock / release_lock

**没有 claim、没有 ack、没有 fail。** `pop()` 是 `zpopmin` 弹出即删
（自己的注释里也写着「可见性超时尚未接线」）。

同一件事在 `commands/queue.py` -> `_RedisQueue.ack()` 里也是 **`return None`**（空实现）。

★ 这不是「文档写错了一个词」：它告诉读者**快照一致性 / 至少一次交付是可用的**，
而实际上 worker 崩溃后那个任务就真的丢了 —— `zpopmin` 弹出就删了载荷。

## 修法（只改文档，不假装实现）

把描述改成实际能做的事，并**显式标出缺的那一块**（含后果：崩溃即丢任务）。

★ 为什么不去实现 claim/ack/fail：它需要真实的 Redis 与多 worker
集成环境才能验证，而本机没有。没验证过的幂等实现比写清楚的缺口更危险。

## 守卫

- 文档不得声称 `RedisFrontier` 有它没有的方法（按 AST 取实际公开方法名比对）；
- 正文必须**明确写出「不提供至少一次交付」**（否则读者仍会误以为它有）；
- **反向对照**：真实存在的方法（push/pop/size/acquire_lock/release_lock）必须仍写在文档里。
"""

from __future__ import annotations

import ast
from pathlib import Path

_REPO = Path(__file__).resolve().parents[3]
_DOC = _REPO / "docs" / "DISTRIBUTED.md"
_SRC = _REPO / "src" / "omnicrawler" / "runtime" / "redis_frontier.py"

#: `DISTRIBUTED.md` 句子里提到、但实现里**不存在**的方法。
#: 它们不能出现在「实现提供…」那句里。
_GHOST_METHODS = ("claim", "ack", "fail")


def _public_methods() -> set[str]:
    tree = ast.parse(_SRC.read_text(encoding="utf-8"))
    cls = next(
        node for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "RedisFrontier"
    )
    return {
        node.name for node in cls.body
        if isinstance(node, ast.FunctionDef) and not node.name.startswith("_")
    }


def test_doc_does_not_promise_methods_the_class_lacks() -> None:
    """★ 核心：文档不得把不存在的方法写成已有能力。"""
    methods = _public_methods()
    text = _DOC.read_text(encoding="utf-8")

    promised = [name for name in _GHOST_METHODS if name in methods]
    if promised:
        # 若将来真接了 ack/fail，这里会提醒去更新本守卫（而不是静默失效）。
        import pytest

        pytest.skip(f"已实现：{promised} —— 本守卫需要同步更新")

    for name in _GHOST_METHODS:
        assert f"{name}/" not in text and f"{name}、" not in text, (
            f"文档仍在把 {name} 当成已有能力：{text[:200]}"
        )


def test_doc_states_the_missing_delivery_guarantee() -> None:
    """★ 必须**明确写出**不提供至少一次交付 —— 否则读者仍会误以为它有。"""
    text = _DOC.read_text(encoding="utf-8")
    assert "至少一次" in text, "文档没有写明「不提供至少一次交付」"
    assert "弹出即删" in text, "文档没有说清当前是「弹出即删」"


def test_real_methods_are_still_documented() -> None:
    """★ 反向对照：真存在的方法不能被该成一无所有。"""
    text = _DOC.read_text(encoding="utf-8")
    for name in ("push", "pop", "acquire_lock", "release_lock"):
        assert name in text, f"文档没提到真存在的 {name}()"


def test_ghost_list_is_not_empty() -> None:
    """空表会让上面的断言恒真。"""
    assert _GHOST_METHODS
