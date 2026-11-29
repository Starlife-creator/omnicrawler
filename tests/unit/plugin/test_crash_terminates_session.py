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


def test_crash_message_carries_error_code(crashing_plugin: Path) -> None:
    """必须带 E_RESOURCE 前缀 —— 否则重试判据识别不到这一类。

    ★ 2026-11-29 CI 三平台红过一次：第一版还断言了 ``"意外退出" in message``，
    而**读到空行**与**读时抛 OSError** 是两条不同的路径（前者 "意外退出"、
    后者 "通信失败"），哪一条先发生取决于平台与管道时序。判据不该钉在措辞上 ——
    真正的不变量是「带 E_RESOURCE 前缀、且不是裸 OSError」。
    """
    session = PluginSubprocessSession(crashing_plugin, "crasher", timeout_seconds=10)
    try:
        message = _crash_once(session)
        assert message.startswith("E_RESOURCE:"), message[:200]
        # 措辞随路径而变（"意外退出" / "通信失败"），两者都是合法崩溃语义。
        assert "意外退出" in message or "通信失败" in message, message[:200]
    finally:
        session._kill()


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
