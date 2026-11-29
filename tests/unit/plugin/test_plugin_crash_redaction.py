"""插件崩溃时的 stderr 尾部必须脱敏（D4.2 接线守卫）。

## 这个文件替代了什么

``plugin_defense.redact_subprocess_output`` 从 2026-09 起就有、也有单测，
但**生产路径一次都没调用过**（`plugin_sandbox` 直接把 `proc.stderr.read()[-500:]`
拼进 `RuntimeError`）。单测测的是「这个函数算得对不对」，测不到「有没有人用它」——
后者只能由「让真实崩溃路径跑一遍」来证明。

## 为什么这条重要

那段 stderr 原文经 `RuntimeError` → `pipeline/_run.py` 的 run summary →
`StateStore.add_error()` → SQLite `errors.message`，成为 GUI 错误对话框与诊断
报告的数据源。插件可以往 stderr 打任意内容（包括它自己拿到的凭据），
而这条路径**不经过** `LOGGER`（那条另有 `redact_url` 兜底）。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from omnicrawler.plugins.plugin_sandbox import PluginSubprocessSession

#: 入口在 import 期就带凭据写 stderr 并**不返回协议响应** —— 命中「意外退出」分支。
#: 刻意不用 textwrap.dedent：三引号内的缩进会被原样写进插件源码，
#: 首行有缩进即 ``IndentationError``（会走「导入失败」的协议响应分支，
#: 测不到 stderr 尾部这条路径）。
_CRASHING_SOURCE = (
    "import sys\n"
    "sys.stderr.write('boot failed: Authorization: Bearer sk-live-SECRETTOKEN123\\n')\n"
    "sys.stderr.write('password=hunter2\\n')\n"
    "sys.stderr.write('url=postgres://user:pw4ssword@db.example:5432/x\\n')\n"
    "sys.stderr.flush()\n"
    "raise SystemExit(3)\n"
)


@pytest.fixture()
def crashing_plugin(tmp_path: Path) -> Path:
    (tmp_path / "leaky_plugin.py").write_text(_CRASHING_SOURCE, encoding="utf-8")
    return tmp_path


def _crash_message(plugin_dir: Path) -> str:
    session = PluginSubprocessSession(plugin_dir, "leaky_plugin", timeout_seconds=15)
    try:
        session.start()
        with pytest.raises(RuntimeError) as excinfo:
            session.call("anything", {})
    finally:
        session._kill()
    return str(excinfo.value)


def test_crash_stderr_is_redacted(crashing_plugin: Path) -> None:
    """真实崩溃路径：凭据不得出现在异常文本里。"""
    message = _crash_message(crashing_plugin)
    assert "插件进程意外退出" in message, message
    # 三种凭据形态都不得漏出
    assert "SECRETTOKEN123" not in message, message
    assert "hunter2" not in message, message
    assert "pw4ssword" not in message, message


def test_crash_stderr_keeps_diagnosable_context(crashing_plugin: Path) -> None:
    """脱敏不能把整段抹掉 —— 仍要能看出「插件启动就崩了」。"""
    message = _crash_message(crashing_plugin)
    assert "boot failed" in message, f"脱敏不能吃掉非凭据的诊断线索: {message}"
    assert "<redacted>" in message, f"凭据位置应显式标记: {message}"
