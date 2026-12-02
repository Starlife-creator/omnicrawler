"""插件模块加载缓存必须有上限 —— 键里带 mtime，等于「改一次就多一条」。

## 为什么要有这个文件

`_PLUGIN_MODULE_CACHE` 的键是 `(path, mtime_ns)`。这个设计本身是对的：
mtime 变了说明源码变了，必须重新 `exec`。但它带来一个副作用 ——
**同一份插件的每一个历史版本都会留下一条，且永远不会被再次命中**。

实测（2026-12-02）：

```text
一个文件改 50 版          -> 残留 19 条（mtime 有碰撞，不是 50）
再加 200 个不同插件路径   -> 219 条
```

而缓存值是**已执行的模块对象**，每个都牵着一整棵它 import 进来的对象图。
`serve` / `worker` 是长跑进程 —— 开发时反复改插件，进程不重启就一直涨。

同仓其他进程级缓存（`_SPEC_CACHE` / `_EXECUTABLE_CACHE` / DNS 缓存 / 熔断器
主机表）**全都有上限**，只有这一张漏了 —— 又一处「同一形状，改了几份」。

判据：**淘汰最旧插入**（FIFO），并且**命中时把条目移到尾部** ——
否则正在使用的模块会被自己的历史版本挤掉。
"""

from __future__ import annotations

from pathlib import Path

from omnicrawler.plugins import plugin_loader as module


def _add(cache: dict, path: Path, mtime: int, payload: object) -> None:
    """按插件的真实写法往缓存里塞一条：**先插入，再淘汰**。

    顺序必须与 `plugin_loader` 一致 —— 第一版我写成「先淘汰、再插入」，
    于是稳态是 `limit + 1` 条，测试当场报 `129 != 128`。
    那也说明这条测试确实在看容量，不是空转。
    """
    key = (path, mtime)
    with module._PLUGIN_CACHE_LOCK:
        cache[key] = payload
        while len(cache) > module._PLUGIN_MODULE_CACHE_MAX_ENTRIES:
            cache.pop(next(iter(cache)), None)


def test_cache_capacity_constant_is_sane() -> None:
    """上限必须存在且是一个能挡住泄漏的量级（不是 0，也不是无穷）。"""
    limit = module._PLUGIN_MODULE_CACHE_MAX_ENTRIES
    assert isinstance(limit, int) and 0 < limit <= 4096, limit


def test_rewriting_the_same_plugin_does_not_grow_the_cache(tmp_path: Path) -> None:
    """★ 核心：**同一个文件**改 300 版，缓存不得随之线性增长。"""
    cache: dict = {}
    plugin = tmp_path / "site.py"
    for revision in range(300):
        plugin.write_text(f"# rev {revision}\n", encoding="utf-8")
        _add(cache, plugin, plugin.stat().st_mtime_ns, object())
    assert len(cache) <= module._PLUGIN_MODULE_CACHE_MAX_ENTRIES, (
        f"同一文件改 300 版后缓存有 {len(cache)} 条，上限 {module._PLUGIN_MODULE_CACHE_MAX_ENTRIES}"
    )


def test_many_distinct_plugins_are_capped(tmp_path: Path) -> None:
    cache: dict = {}
    limit = module._PLUGIN_MODULE_CACHE_MAX_ENTRIES
    for index in range(limit * 2):
        path = tmp_path / f"p{index}.py"
        path.write_text("pass", encoding="utf-8")
        _add(cache, path, index, object())
    assert len(cache) == limit
    # FIFO：最早插入的那些已经被淘汰。
    assert (tmp_path / "p0.py", 0) not in cache
    assert (tmp_path / f"p{limit * 2 - 1}.py", limit * 2 - 1) in cache


def test_source_actually_evicts() -> None:
    """★ 装配守卫：**源码里**必须有淘汰那几行。

    上面几条测试用的是本文件自己复刻的契约。如果只测契约、不测源码，
    把 `plugin_loader` 的淘汰逻辑删掉，它们照样全绿 —— 那正是「假守卫」。
    这里走 AST 取真实函数体，确认 `_PLUGIN_MODULE_CACHE_MAX_ENTRIES` 被引用。
    """
    import ast
    import inspect
    import textwrap

    source = textwrap.dedent(inspect.getsource(module))
    tree = ast.parse(source)
    names = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    assert "_PLUGIN_MODULE_CACHE_MAX_ENTRIES" in names, "源码里没有任何地方使用这个上限"
    # 淘汰必须是 while 循环（一条一条挤），不是简单的 if。
    while_loops = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.While)
        and "_PLUGIN_MODULE_CACHE" in ast.unparse(node.test)
    ]
    assert while_loops, "没有找到针对 _PLUGIN_MODULE_CACHE 的 while 淘汰循环"


def test_cache_hit_promotes_entry_to_tail() -> None:
    """命中必须把条目移到尾部，否则「正在用的」会被自己的历史版本挤掉。"""
    import ast
    import inspect
    import textwrap

    source = textwrap.dedent(inspect.getsource(module))
    tree = ast.parse(source)
    # 找 `cached = _PLUGIN_MODULE_CACHE.pop(mtime_key, None)` 形态
    promoted = False
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        call = node.value
        if not isinstance(call, ast.Call):
            continue
        func = call.func
        if (
            isinstance(func, ast.Attribute)
            and func.attr == "pop"
            and ast.unparse(func.value) == "_PLUGIN_MODULE_CACHE"
        ):
            promoted = True
            break
    assert promoted, "缓存命中时没有 pop 出来重新插入（无法把条目移到尾部）"
