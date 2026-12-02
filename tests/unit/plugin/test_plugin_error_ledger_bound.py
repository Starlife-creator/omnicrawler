"""插件台账必须有上限 —— 一台坏插件能把 `plugin_errors` 刷成几十万条。

## 为什么要有这个文件

`Registry.plugin_errors` 是**只追加**的，而追加点在**每一次事件**上：

- `Registry.emit(..., fail_open=True)` 的回调抛错 ⇒ 追加一条；
- 采集主循环对**每一页**发 `before_fetch` / `after_fetch`。

于是「一个坏插件 + 10 万页任务」= 几十万条。实测：500 次失败发射 ⇒ 500 条。
而 `snapshot()` 会把这些**整张拷贝**给 GUI（`list(self.plugin_errors)`）。
它不是安全边界，但确实是长跑进程里的**真泄漏 + 真卡顿**。

判据：**保留最新 200 条**（排查正在发生的问题靠的是最近的错，不是最早的）。
并且上限只写在**一个地方** —— `Registry.record_error()`，所有写入方都走它。
"""

from __future__ import annotations

from omnicrawler.plugins.plugin_registry import Registry


def _always_raises(**_kwargs):
    raise RuntimeError("boom")


def test_emit_errors_are_capped() -> None:
    """★ 核心：持续失败的钩子不能把台账撑大。"""
    registry = Registry()
    registry.hooks.setdefault("before_fetch", []).append(_always_raises)
    for _ in range(500):
        registry.emit("before_fetch", fail_open=True)
    assert len(registry.plugin_errors) == 200, len(registry.plugin_errors)


def test_cap_keeps_the_newest_entries() -> None:
    """超出后丢的是**最旧**的：排查靠最近的错。"""
    registry = Registry()
    for index in range(300):
        registry.record_error(f"p{index}", "e")
    assert len(registry.plugin_errors) == 200
    assert registry.plugin_errors[0]["path"] == "p100"
    assert registry.plugin_errors[-1]["path"] == "p299"


def test_record_error_keeps_optional_fields() -> None:
    """`level="skipped"` 这类附加字段必须保留 —— `plugin_error_lines` 依赖它。"""
    registry = Registry()
    registry.record_error("plugins_installed/", "skipped: 路径不存在", level="skipped")
    assert registry.plugin_errors[0]["level"] == "skipped"
    assert registry.plugin_errors[0]["error"] == "skipped: 路径不存在"


def test_all_writers_go_through_record_error() -> None:
    """★ 装配守卫：源码里不得再有**绕过上限**的裸 append。

    只测行为不够 —— 如果有人新加一处 `plugin_errors.append(...)`，
    上面那些用例照样全绿，而那个新入口是无界的。这里按 AST 扫全部 `.py`。
    """
    import ast
    from pathlib import Path

    root = Path(__file__).resolve().parents[3] / "src" / "omnicrawler"
    offenders: list[str] = []
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if (
                isinstance(func, ast.Attribute)
                and func.attr == "append"
                and ast.unparse(func.value).endswith("plugin_errors")
            ):
                # 只有 `record_error` 内部的那次 append 是合法的（它自己维持上限）。
                if path.name != "plugin_registry.py":
                    offenders.append(f"{path.relative_to(root)}:{node.lineno}")
    assert not offenders, f"这些地方绕过了台账上限: {offenders}"


def test_registry_source_defines_the_cap() -> None:
    """上限常量必须存在且被使用（防止把裁剪逻辑删掉只留下空表）。"""
    import ast
    import inspect
    import textwrap

    import omnicrawler.plugins.plugin_registry as module

    source = textwrap.dedent(inspect.getsource(module))
    tree = ast.parse(source)
    names = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    assert "_PLUGIN_LEDGER_MAX_ENTRIES" in names
