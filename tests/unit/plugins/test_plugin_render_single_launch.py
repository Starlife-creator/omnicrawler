"""插件渲染的浏览器启动必须只有**一份**实现（安全策略单一来源守卫）。

## 缺陷形状（2026-11-29）

``plugin_render.BrowserRuntimeManager` 的 ``snapshot`` 与 ``stream`` 里，
原本各有一份**逐字相同**的：

```python
browser = playwright.chromium.launch(
    headless=True,
    args=["--disable-extensions", "--disable-background-networking"],
    channel=launch_channel(),
)
```

这两行不是普通样板 —— 它是**安全策略**（禁扩展、禁后台网络）：
漏改一份就是「一个入口守住了、另一个没守住」，而且不会有任何测试红。

## 判据

``src/omnicrawler` 里 ``<something>.chromium.launch(...)`` 只能出现在
`plugin_render._launch_render_browser` 内（唯一实现点）。
"""

from __future__ import annotations

import ast
from pathlib import Path

_SRC = Path(__file__).resolve().parents[3] / "src" / "omnicrawler"
_ALLOWED = Path("plugins") / "plugin_render.py"


def _launch_calls(path: Path) -> list[int]:
    """返回 ``X.chromium.launch(...)`` 形式的行号（X 可以是任意表达式）。"""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    except SyntaxError:
        return []
    lines: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Attribute) or func.attr != "launch":
            continue
        inner = func.value
        if isinstance(inner, ast.Attribute) and inner.attr == "chromium":
            lines.append(node.lineno)
    return lines


def test_chromium_launch_has_a_single_implementation() -> None:
    """★ 核心判据：全 src 只有一处 ``.chromium.launch(...)``（在 plugin_render 的 helper 里）。"""
    offenders: list[str] = []
    for path in _SRC.rglob("*.py"):
        relative = path.relative_to(_SRC)
        calls = _launch_calls(path)
        if relative == _ALLOWED:
            # 允许 1 处；多于此说明又出现了副本
            if len(calls) > 1:
                offenders.append(f"{relative}: {calls}")
        elif calls:
            offenders.append(f"{relative}: {calls}")
    assert not offenders, f"这些地方各自拉起了 chromium，应该统一到 _launch_render_browser: {offenders}"


def test_render_module_actually_uses_the_helper() -> None:
    """两条渲染路径都必须走 helper（删掉调用、改回手写应当红）。"""
    module = _SRC / "plugins" / "plugin_render.py"
    tree = ast.parse(module.read_text(encoding="utf-8"))
    names = [
        node.func.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    ]
    assert names.count("_launch_render_browser") == 2, (
        f"snapshot 与 stream 都应调用 _launch_render_browser，实际 {names.count('_launch_render_browser')} 次"
    )
