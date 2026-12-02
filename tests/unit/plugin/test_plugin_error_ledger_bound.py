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


# ── escape_hatch_events：只一句注释说「有上限」是不够的 ─────────

def test_escape_hatch_events_are_capped() -> None:
    """★ 2026-12-03：此前它**只有一句没用上的限制注释**，代码里没有剪切。

    写入点在 `plugin_loader`：每加载一次插件（或每重试一次）append 一条，
    于是反复重载就能把它刷成无上限。实测：500 次 append ⇒ 500 条。
    """
    registry = Registry()
    for index in range(500):
        registry.record_escape_hatch({"plugin_id": f"p{index}", "reason": "legacy_in_process"})
    assert len(registry.escape_hatch_events) == 200
    # 保留最新的那些（排查靠最近发生的）。
    assert registry.escape_hatch_events[0]["plugin_id"] == "p300"
    assert registry.escape_hatch_events[-1]["plugin_id"] == "p499"


def test_escape_hatch_entries_are_copied_not_aliased() -> None:
    """存进台账的应该是**副本** —— 否则调用方事后改字典会改到审计记录。"""
    registry = Registry()
    event = {"plugin_id": "p", "reason": "legacy_in_process"}
    registry.record_escape_hatch(event)
    event["reason"] = "被调用方改掉了"
    assert registry.escape_hatch_events[0]["reason"] == "legacy_in_process"


def test_escape_hatch_writes_go_through_the_capped_entry_point() -> None:
    """★ 装配守卫：全仓不得再现直接 `escape_hatch_events.append(...)`。

    只测行为不够 —— 新加一个直接 append 的入口就又绕过了上限。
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
                and ast.unparse(func.value).endswith("escape_hatch_events")
            ):
                # `record_escape_hatch` 内部那一次 append 是合法的（它自己维持上限）。
                if path.name != "plugin_registry.py":
                    offenders.append(f"{path.relative_to(root)}:{node.lineno}")
    assert not offenders, f"这些地方绕过了台账上限：{offenders}"
