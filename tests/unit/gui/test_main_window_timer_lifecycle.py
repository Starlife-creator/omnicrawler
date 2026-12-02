"""主窗口关闭时不得留下活着的定时器。

## 为什么

`AGENTS.md` 原则 5：「**Qt 改动必配生命周期路径**」——
任何异步 / 动画 / 计时器 / 线程改动，都要设计析构、取消、幂等关闭。

实测（2026-12-03）：`MainWindow._workspace_sync_timer` 是一个
`setSingleShot(True)` 的 300ms 去抖定时器，但**全仓没有一处 `stop()`**。

窗口关闭时它可能正在倒计时，到点后会去调
`_sync_workspace_to_editor()` ⇒ 读 `self._yaml_editor`。而那个控件已随主窗口进
关闭流程——是一个真的“关窗后还在跑”的路径。

★ 窗口小不等于可以不管：**它是「有就要停」的硬约束**，
而且这类漏洞只会在「恰好 300ms 内关窗」时出现 —— 难复现、也难归因。

## 为什么扫「整个 gui 包」而不只扫 main.py

清理序列已下沉到 `delegates/shutdown.py`（那里写 `mw._workspace_sync_timer.stop()`）。
守卫若只扫 `main.py`，会在**正确的搬家之后**误报缺陷 ——
那是守卫自己在拒绝改进。所以扫范围是整个 `gui/`。
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

_REPO = Path(__file__).resolve().parents[3]
_GUI = _REPO / "src" / "omnicrawler" / "gui"
_MAIN = _GUI / "main.py"


def _gui_sources() -> dict[Path, str]:
    """整个 gui 包的源码（搬家不应让守卫误报）。"""
    return {
        path: path.read_text(encoding="utf-8")
        for path in sorted(_GUI.rglob("*.py"))
        if "__pycache__" not in path.parts
    }


def _main_window_timers() -> set[str]:
    """`MainWindow` 里 「`self.X = QTimer(...)`」形式声明的定时器名。"""
    tree = ast.parse(_MAIN.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Call):
            continue
        func = node.value.func
        func_name = func.id if isinstance(func, ast.Name) else (
            func.attr if isinstance(func, ast.Attribute) else ""
        )
        if func_name != "QTimer":
            continue
        for target in node.targets:
            if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name):
                if target.value.id == "self":
                    names.add(target.attr)
    return names


def test_main_window_declares_some_timers() -> None:
    """★ 假空集守卫：一个定时器都没找到 ⇒ 扫描已失效，下面的断言都恒真。"""
    timers = _main_window_timers()
    assert timers, "MainWindow 里一个 self.QTimer 都没找到"
    assert "_workspace_sync_timer" in timers, (
        f"定时器名已改（当前：{sorted(timers)}）—— 本守卫需要同步更新"
    )


def test_every_main_window_timer_is_stopped_somewhere_in_gui() -> None:
    """★ 每个定时器都必须至少有一处 `stop()`（主类或任意委托）。

    只钉一个定时器会让下一个新加的又漏掉。
    """
    sources = _gui_sources()
    missing: list[str] = []
    for name in sorted(_main_window_timers()):
        # 形如 `self._x.stop()` 或 `mw._x.stop()`（任意接收者）。
        pattern = re.compile(rf"\.{re.escape(name)}\.stop\(\)")
        if not any(pattern.search(text) for text in sources.values()):
            missing.append(name)
    assert not missing, (
        f"这些定时器从来没被停过：{missing}\n"
        "它们属于 AGENTS.md 原则 5 的硬约束范围"
    )


def test_teardown_stops_timers_before_home_shutdown() -> None:
    """语义位置：必须在 `_home.shutdown()` **之前**（那之后已经在拆东西了）。"""
    shutdown_py = _GUI / "shutdown_coordinator.py"
    assert shutdown_py.is_file(), "关闭清理模块不存在 —— 本守卫需要同步更新"
    text = shutdown_py.read_text(encoding="utf-8")
    stop_at = text.find("_workspace_sync_timer.stop()")
    home_at = text.find("_home.shutdown()")
    assert stop_at >= 0, "清理序列里没有停它"
    assert home_at >= 0
    assert stop_at < home_at, "它在 `_home.shutdown()` 之后才被停 —— 已经晚了"
