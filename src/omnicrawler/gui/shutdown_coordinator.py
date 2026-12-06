"""主窗口的关闭清理序列（顺序即契约）。

## 为什么要存在

`closeEvent` 里那段清理序列原本占了 25 行，而 `main.py` 是组合根，
它的规模受 `tools/gates/check_main_window_size.py` 的 ratchet 门禁管理（**只降不升**），
且当前基线是「逐项顶格」的 —— 任何一行增加都会被拦。

把它整块搬走，既让「关窗必须停哪些东西」变成一个可单独阅读的清单，
也让主类回到「组合顺序 + 跨面板协调」的职责。

## ★ 为什么是「函数」而不是委托对象

`gui/delegates/` 下的委托都继承 `_BaseDelegate`，而 `_base` 本身在 GUI 循环依赖里。
实测：把它写成委托对象后，环预算从
`41/65/14` 涨到 `42/67/15`（modules/edges/largest_component），门禁判红。

而这段逻辑**本来就不需要持有主窗口引用** —— 它在关窗时跑一次就结束。
所以写成无状态函数，参数就是主窗口：模块本身**零内部依赖**，
不进入任何循环依赖，环预算一分不占。

## 搬运纪律

**不改语句顺序**、**不改调用目标**。下面的顺序就是原来 `closeEvent` 里的顺序，
一条都没动 —— 关闭顺序错了会抢在某个组件还没停就去拆它，
而那种 bug 在离屏测试里只表现为「偶尔崩」。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .main import MainWindow


def teardown(mw: MainWindow) -> None:
    """停掉所有随窗口存亡的常驻者。**只在真正关闭时调一次**。"""
    mw._autosave.stop()
    # ★ 2026-12-03：去抖定时器也要停。
    #   它是 setSingleShot(True)，但当前有一次 300ms 尚未触发时，
    #   窗口已关而它仍会在事件循环里到点 ⇒ 去读已销毁的 editor。
    #   实测风隙很小（可靠复现要造就很麻烦），但「关窗时不留活的定时器」
    #   是本仓对 Qt 改动的硬约束（AGENTS.md 原则 5）。
    mw._workspace_sync_timer.stop()
    mw._home.shutdown()
    # An unsaved or recovered draft is the only durable copy of the user's
    # work. Closing the window must not erase it. Saved configurations may
    # discard their redundant crash-recovery draft.
    if mw._config_path is not None and not mw._config_delegate.has_unsaved_changes():
        mw._autosave.delete_draft()
    # 变更监测的轮询必须随窗口关闭停止（否则关闭后仍可能启动一次无人等待的检查）
    mw._change_monitor.shutdown()
    # U3：登录会话页的轮询定时器同样随窗口关闭停止
    mw._login_session.shutdown()
    # Q1：QML 试点页释放 QML 资源与主题信号连接
    if hasattr(mw, "_qml_showcase"):
        mw._qml_showcase.shutdown()
    mw._release_probe_fetcher()
    mw._clear_plugin_ui()
    if mw._builtin_background_controller is not None:
        mw._builtin_background_controller.close()
        mw._builtin_background_controller = None
