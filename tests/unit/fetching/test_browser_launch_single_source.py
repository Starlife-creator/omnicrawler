"""「按 spec 拉起 Playwright 引擎」必须只有**一份**实现（重复实现守卫）。

## 缺陷形状（2026-11-29）

``browser_pool.py` 里是这样拉起的：

```python
browser_engine = getattr(playwright, runtime_spec.engine_family, playwright.chromium)
browser = browser_engine.launch(**launch_kwargs(runtime_spec))
```

而 `browser_launch.py` 里有一个**写着同样两行**的函数：

```python
def launch_playwright_browser(playwright, spec, *, headless=None):
    launcher = getattr(playwright, spec.engine_family, playwright.chromium)
    return launcher.launch(**launch_kwargs(spec, headless=headless))
```

**它的调用者数量 = 0**（全仓唯一的引用就是它自己的 `def`）。

两份「按 spec 拉起引擎」的实现并存是典型的「改一处忘另一处」种子：
将来给 `launch_kwargs` 加参数、或给某个引擎族加特殊处理，只有一份会被改。

## 判据

1. ``getattr(playwright, ...).launch(...)` 这种**直接拉起**在 `src` 里只能出现在
   `browser_launch.launch_playwright_browser` 内（单一实现点）。
2. `browser_pool` 必须调用那个函数，而不是自己拼。
"""

from __future__ import annotations

import ast
from pathlib import Path

_SRC = Path(__file__).resolve().parents[3] / "src" / "omnicrawler"

#: 唯一允许直接 ``launcher.launch(...)`` 的模块。
_SINGLE_IMPLEMENTATION = Path("fetching") / "browser_launch.py"


def test_only_browser_launch_launches_playwright_directly() -> None:
    """★ 核心判据：直接拉起 Playwright 引擎的地方只能有一处。"""
    offenders: list[str] = []
    for path in _SRC.rglob("*.py"):
        relative = path.relative_to(_SRC)
        if relative == _SINGLE_IMPLEMENTATION:
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            # 只认 ``getattr(playwright, ...).launch(...)`` —— 这是**拉起引擎**的形态。
            # 不能只匹配 ``getattr(playwright, ...)``：清理路径里的
            # ``getattr(playwright, "stop", None)`` 是合法用法，会把判据变成噪声红。
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if not isinstance(func, ast.Attribute) or func.attr != "launch":
                continue
            target = func.value
            if not isinstance(target, ast.Call):
                continue
            if not (isinstance(target.func, ast.Name) and target.func.id == "getattr"):
                continue
            if not target.args:
                continue
            first = target.args[0]
            if isinstance(first, ast.Name) and first.id == "playwright":
                offenders.append(f"{relative}:{node.lineno}")
    assert not offenders, (
        "这些地方自己拼了 Playwright 引擎拉起，应该改用 "
        f"browser_launch.launch_playwright_browser（唯一实现点）: {offenders}"
    )


def test_browser_pool_calls_the_shared_launcher() -> None:
    """browser_pool 必须**调用**共享函数（删掉调用、改回手写也应当红）。"""
    pool = _SRC / "fetching" / "browser_pool.py"
    tree = ast.parse(pool.read_text(encoding="utf-8"))
    called = {
        node.func.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    assert "launch_playwright_browser" in called, (
        "browser_pool 没有调用 launch_playwright_browser —— 又退回手写副本了？"
    )
