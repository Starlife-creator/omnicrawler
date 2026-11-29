"""站点智能识别必须有 GUI 入口（接线守卫）。

## 接线前的状态

整条链路是完整的：

```
菜单项 → MainWindow._inspect_site → ConfigManagerDelegate.inspect_site
      → SiteInspectionWorker（安全探测）
      → on_site_inspected（页面类型 / CMS / 分页 / 推荐模板 / 一键套用）
```

但 **``_inspect_site`` 零调用方** —— 没有菜单项、没有按钮、没有快捷键。
用户只能在 CLI 用 ``omnicrawler templates inspect <URL>`` 拿到同样的信息，
而 GUI 那个「套用推荐模板」的动作根本没机会执行。

## ★ 判据必须认「作为参数传出去的回调」

第一版只收 ``Call`` 节点的函数名，于是 ``connect(mw._inspect_current_site)``
这种**把方法当值传出去**的写法完全看不到 —— 而这恰恰是 Qt 连接信号的标准写法。
反向断言会当场把它变成「假守卫」。现在同时收集：

- ``Call`` 的 func（直接调用）；
- ``Name`` / ``Attribute`` 出现在 ``.connect(...)` 参数里的（信号回调）。

## 为什么用 AST 而不是构造真窗口

``MainWindow()`` 需要首启引导 / 资源探测（历史教训：它会挂住 GUI 单测）。
要证明的是「入口存在且连到识别函数」，不是「菜单长什么样」。
"""

from __future__ import annotations

import ast
from pathlib import Path

_SRC = Path(__file__).resolve().parents[3] / "src" / "omnicrawler" / "gui"


def _reachable_names(path: Path, func_name: str) -> set[str]:
    """函数体内「被调用」或「作为信号回调传出去」的名字。"""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == func_name:
            names: set[str] = set()
            for sub in ast.walk(node):
                if not isinstance(sub, ast.Call):
                    continue
                func = sub.func
                if isinstance(func, ast.Name):
                    names.add(func.id)
                elif isinstance(func, ast.Attribute):
                    names.add(func.attr)
                # 信号连接：connect(mw._inspect_current_site) —— 参数是引用而非调用
                if isinstance(func, ast.Attribute) and func.attr == "connect":
                    for arg in sub.args:
                        if isinstance(arg, ast.Attribute):
                            names.add(arg.attr)
                        elif isinstance(arg, ast.Name):
                            names.add(arg.id)
            return names
    raise AssertionError(f"{path.name} 里找不到 {func_name}")


def test_menu_has_site_inspection_action() -> None:
    reachable = _reachable_names(_SRC / "delegates" / "menu.py", "setup")
    assert "_inspect_current_site" in reachable, (
        "菜单里必须有站点识别入口 —— 否则那条链路永远不会执行"
    )


def test_entry_dispatches_to_inspection() -> None:
    # ★ 入口放在 MenuBuilder 而不是 MainWindow：主窗口有行数/方法数预算
    # （check_main_window_size 会判红），而这段逻辑与菜单职责同层。
    reachable = _reachable_names(_SRC / "delegates" / "menu.py", "_inspect_current_site")
    assert "_inspect_site" in reachable, "入口必须连到 _inspect_site（否则点了没反应）"


def test_entry_handles_missing_url() -> None:
    """空网址必须给出提示，而不是静默返回（「点了没反应」= 用户以为坏了）。"""
    reachable = _reachable_names(_SRC / "delegates" / "menu.py", "_inspect_current_site")
    assert "information" in reachable, "缺网址时应给出可操作提示"


def test_inspect_site_still_reaches_delegate() -> None:
    reachable = _reachable_names(_SRC / "main.py", "_inspect_site")
    assert "inspect_site" in reachable, "_inspect_site 必须委托给 config delegate"
