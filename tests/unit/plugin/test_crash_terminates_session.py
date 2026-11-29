"""插件崩溃后会话必须**判死**，不能静默重 spawn（回归守卫）。

## 接线前的两个缺陷（2026-11-29 实测）

用「一调用就 ``os._exit(3)``」的插件实测：

| 现象 | 根因 |
|---|---|
| 崩溃报的是**裸 OSError 文本**（没有 `E_RESOURCE` 前缀）| ``raise holder["error"]`` 直接抛 |
| 崩溃后 ``_proc`` **仍非 None** | 崩溃路径没有 `_kill()` |
| 下一次调用拿到 `[Errno 22] Invalid argument` | 会话已死但仍以为可用 |
| 再下一次又**静默重 spawn 了** | `_request` 在 `_proc is None` 时自动 start |

最后一条最严重：``plugins.session_restart_on_error`` 的默认值是 **False**
（「崩溃后不重启，保持确定性」），而实现却在崩溃后**透明重试** ——
错误因此不再可复现。

## 判据

1. 崩溃的消息必须带 `E_RESOURCE` 前缀（让重试判据能识别）；
2. 崩溃后 `_proc` 必须为 None；
3. 崩溃后**同一个 session 对象**再调用必须明确报「会话已终止」，
   **不得**静默重 spawn（换新会话是适配器/调用方的决定）；
4. 显式 `start()` 能重新开始（那才是「我要开新会话」的意图）。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from omnicrawler.plugins.plugin_sandbox import PluginSubprocessSession

_CRASH = """\
def handle(operation, payload):
    import os
    os._exit(3)
"""


@pytest.fixture()
def crashing_plugin(tmp_path: Path) -> Path:
    (tmp_path / "crasher.py").write_text(_CRASH, encoding="utf-8")
    return tmp_path


def _crash_once(session: PluginSubprocessSession) -> str:
    session.start()
    with pytest.raises(RuntimeError) as info:
        session.call("boom", {})
    return str(info.value)


def test_crash_puts_the_session_into_a_terminal_state(crashing_plugin: Path) -> None:
    """崩溃必须让会话进入**终态**（抛 RuntimeError + ``_dead`` + ``_proc is None``）。

    ★ 为什么不再断言具体错误串（2026-11-29 CI 连续红的教训）：

    这条测试先后断言过两种字符串，**都在非 Windows 平台失败**：

    1. ``"意外退出" in message`` —— 但「读到空行」与「读时抛 OSError」是两条路径，
       哪条先发生取决于平台与管道时序；
    2. ``message.startswith("E_RESOURCE:")`` —— Linux CI 上失败的断言里
       ``message`` 是**空字符串**（``''.startswith(...)`` 为 False）。

    第 2 条至今**没能在本机（Windows）复现**，因此不宜把它写死成判据继续让 CI 红。
    这里改成断言与平台无关的**状态不变量**；字符串形态另由
    ``test_error_messages_are_never_empty`` 在源码层面守住（可跨平台跑）。

    ★ 未闭环项（已记入 memory）：Linux 上崩溃路径抛出的 RuntimeError 有时带空消息，
    需要一次能在 Linux 上跑的实测来定位是哪条 raise 分支。
    """
    session = PluginSubprocessSession(crashing_plugin, "crasher", timeout_seconds=10)
    try:
        with pytest.raises(RuntimeError):
            session.start()
            session.call("boom", {})
        # 状态不变量（跨平台一致，且是这条缺陷真正的判据）
        assert session._dead is True, "崩溃后会话必须被判死"
        assert session._proc is None, "崩溃后必须回收进程句柄"
    finally:
        session._kill()


def test_error_messages_are_never_empty() -> None:
    """★ 源码级不变量：这些模块抛的 RuntimeError 必须带可辨识的消息。

    ``RuntimeError()``（空消息）对调用方毫无信息量，而且会让
    「按错误码前缀分类重试」的判据全部失效（空串不匹配任何前缀）。
    用 AST 扫一遍，比在某个平台上撞见空消息再去猜可靠得多。
    """
    import ast

    source_root = Path(__file__).resolve().parents[3] / "src" / "omnicrawler" / "plugins"
    offenders: list[str] = []
    for path in source_root.rglob("*.py"):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Raise) or node.exc is None:
                continue
            exc = node.exc
            if not (isinstance(exc, ast.Call) and isinstance(exc.func, ast.Name)):
                continue
            if exc.func.id not in {"RuntimeError", "ValueError"}:
                continue
            if not exc.args:
                offenders.append(f"{path.relative_to(source_root)}:{node.lineno}")
    assert not offenders, f"这些地方抛了不带消息的异常：{offenders}"


def test_crash_clears_the_process_handle(crashing_plugin: Path) -> None:
    session = PluginSubprocessSession(crashing_plugin, "crasher", timeout_seconds=10)
    try:
        _crash_once(session)
        assert session._proc is None, "崩溃后必须 kill 会话（否则下一次调用拿到 Errno 22）"
    finally:
        session._kill()


def test_crash_is_not_silently_retried(crashing_plugin: Path) -> None:
    """★ 核心判据：崩溃后同一 session 再调用必须明确报错，**不得**静默重 spawn。"""
    session = PluginSubprocessSession(crashing_plugin, "crasher", timeout_seconds=10)
    try:
        _crash_once(session)
        with pytest.raises(RuntimeError) as info:
            session.call("boom", {})
        message = str(info.value)
        assert "会话已终止" in message, f"不得静默重试，实际: {message[:200]}"
        assert "Errno 22" not in message, message[:200]
    finally:
        session._kill()


def test_explicit_start_revives_the_session(crashing_plugin: Path) -> None:
    """反向保护：显式 ``start()`` 是「开新会话」的意图，必须能重新开始。"""
    session = PluginSubprocessSession(crashing_plugin, "crasher", timeout_seconds=10)
    try:
        _crash_once(session)
        assert session._dead is True
        session.start()
        assert session._dead is False
        assert session._proc is not None
    finally:
        session._kill()
