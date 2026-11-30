"""孤儿 worker 必须自己退出（2026-11-29 实测缺陷的守卫）。

## 现场

本机实测有 **6 个 ``omnicrawler.runtime.worker_main`` 进程从 2026-11-25 一直
活到 2026-11-29**（3 天），每个仍占着 ``AF_PIPE`` 监听、阻塞在 ``accept()`。
它们的 ``worker-session.json`` 早已随测试临时目录被删掉 —— 宿主再也不会来连。

根因不是「忘记 wait」：worker 是 ``DETACHED_PROCESS`` 故意脱钩的（GUI 关掉后任务
要继续跑）。缺的是**反方向**的判据：宿主不再认识我时，我怎么知道该退出。

## 判据

会话文件消失 ≥ 宽限期 ⇒ 进程退出。这里用**比生产宽限期更短**的值跑一次真实
子进程，确认它真的会自己走 —— 而不是只测「函数返回了 True」。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_VENV_PYTHON = _REPO_ROOT / ".venv" / "Scripts" / "python.exe"

#: 「Windows 命名管道路径」判据，**逐条**应用而不是模块级 ``pytestmark``。
#:
#: ★ 2026-11-30 修：原先写成模块级 ``pytestmark``，于是 ``test_module_is_collectable_on_every_platform``
#: 也一起被跳过了 —— 而那正是**唯一**能在 Linux/macOS 上抓到收集期崩溃的守卫。
#: 模块级跳过 = 守卫在最需要它的平台上不存在，等于没装。
_windows_only = pytest.mark.skipif(
    os.name != "nt", reason="Windows 命名管道路径才有此历史形态"
)


def _named_pipe_available() -> bool:
    """能否**真的建一个命名管道**。受限沙箱里 `CreateNamedPipe` 会抛 WinError 5。

    2026-11-30 实测：在只读 / 受限沙箱里 worker 一起步就
    `PermissionError: [WinError 5]`（`multiprocessing.connection.Listener.accept`），
    于是断言 `watchdog 生效前不应退出` 直接失败 —— 那是**环境禁止命名管道**，
    不是 watchdog 坏了。生产环境（普通用户态）不存在这个限制，CI 上正常通过。

    ★ 2026-11-30 修：**必须先判平台**。这个函数在模块导入期就被
    `pytest.mark.skipif` 求值，而 `AF_PIPE` 在 Linux/macOS 上抛的是
    `ValueError: Family AF_PIPE is not recognized.` —— 不是 `OSError`，
    于是整个文件在**收集阶段**就崩（实测 ubuntu / macos 两个 CI job 双红）：

    .. code-block:: text

       ERROR collecting tests/unit/runtime/test_worker_orphan_watchdog.py
       ValueError: Family AF_PIPE is not recognized.
       !!!!! Interrupted: 1 error during collection !!!!!

    这是「Windows 上恰好正确」的典型：本机永远看不到，CI 三平台里两红。
    """
    # 非 Windows 没有命名管道这个概念（AF_PIPE 只在 nt 上定义）。
    if os.name != "nt":  # pragma: no cover - 非 Windows 平台
        return False

    import multiprocessing.connection
    import threading

    address = rf"\\.\pipe\omnicrawler-probe-{os.getpid()}"
    try:
        listener = multiprocessing.connection.Listener(address, family="AF_PIPE")
    except (OSError, ValueError):
        # OSError: 沙箱拒绝 CreateNamedPipe；ValueError: 平台不认这个 family。
        # 两种都不是「代码坏了」，一律按「能力不可用」处理。
        return False

    # ★ 只「建得出来」不够：受限沙箱里第一实例能建、**第二实例**（accept 内部
    #   再 CreateNamedPipe 一个实例）才被拒，报 PermissionError WinError 5。
    #   那正是 worker 启动时的现场。所以判据必须是 accept 也走得通。
    outcome: dict[str, bool] = {}

    def _try_accept() -> None:
        try:
            listener.accept()
        except OSError:
            outcome["ok"] = False
        else:  # pragma: no cover - 没有对端时 accept 会阻塞到超时
            outcome["ok"] = True

    thread = threading.Thread(target=_try_accept, daemon=True)
    thread.start()
    thread.join(2.0)
    try:
        listener.close()
    except OSError:
        pass
    # 线程仍阻塞 ⇒ 说明 accept 在等连接（管道可用），不是权限问题。
    return outcome.get("ok", True)


_named_pipe_missing = pytest.mark.skipif(
    not _named_pipe_available(),
    reason="环境禁止创建命名管道（受限沙箱）：worker 无法监听，孤儿判定无法验证",
)


def _python() -> str:
    return str(_VENV_PYTHON) if _VENV_PYTHON.is_file() else sys.executable


@_windows_only
@_named_pipe_missing
def test_worker_exits_when_session_file_disappears(tmp_path: Path) -> None:
    """会话文件删除后，worker 必须在「宽限期 + 余量」内退出。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    session_file = workspace / "worker-session.json"
    config_file = tmp_path / "c.yaml"
    config_file.write_text(
        "project:\n  name: orphan\n"
        f"workspace: {workspace.as_posix()}\n"
        "source:\n  kind: incremental\n  seeds:\n    - https://example.com/\n"
        "extract:\n  mode: html\n  fields:\n    title:\n      selector: title\n",
        encoding="utf-8",
    )
    address = rf"\\.\pipe\omnicrawler-orphan-{os.getpid()}"
    session_file.write_text(
        json.dumps(
            {
                "session_id": f"orphan{os.getpid()}",
                "config_path": str(config_file),
                "workspace": str(workspace),
                "address": address,
                "family": "AF_PIPE",
                "auth_token": "t" * 32,
                "pid": 0,
                "status": "starting",
                "created_at": "2026-11-29T00:00:00Z",
                "resume_from_checkpoint": False,
            }
        ),
        encoding="utf-8",
    )

    proc = subprocess.Popen(
        [_python(), "-m", "omnicrawler.runtime.worker_main", "--session", str(session_file)],
        cwd=str(_REPO_ROOT),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        # 等它起来（会话文件被 worker 改写成 running）
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                data = json.loads(session_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                time.sleep(0.2)
                continue
            if data.get("status") == "running":
                break
            time.sleep(0.2)
        else:
            pytest.fail("worker 未在 20s 内进入 running")

        assert proc.poll() is None, "watchdog 生效前不应退出"

        # 删掉会话文件 → 触发孤儿判定（宽限 30s，给 60s 余量）
        session_file.unlink()
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            time.sleep(0.5)
        assert proc.poll() is not None, (
            "会话文件消失后 worker 仍存活 —— 这正是 6 个孤儿进程的成因"
        )
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)

# ── 跨平台可收集性守卫（2026-11-30 CI 三平台双红） ──────────────────

def test_module_is_collectable_on_every_platform() -> None:
    """导入期不得抛异常 —— 这一条在**任何**平台都必须绿。

    反面事故：``_named_pipe_available()`` 曾在模块级 ``pytestmark`` 里被求值，
    而 ``Listener(..., family="AF_PIPE")`` 在 Linux/macOS 上抛 ``ValueError``，
    于是 ubuntu / macos 两个 CI job **在收集阶段**就崩：

    .. code-block:: text

       ERROR collecting tests/unit/runtime/test_worker_orphan_watchdog.py
       ValueError: Family AF_PIPE is not recognized.

    本机（Windows）永远看不到 —— 典型的「Windows 上恰好正确」。
    所以这条守卫**不能**只在 nt 上跑（模块级 ``pytestmark`` 会把它一起跳过），
    它只做一件事：把探测函数在两种平台语义下各调用一次，断言都不抛。
    """
    import multiprocessing.connection

    real_name = os.name
    try:
        for fake in ("posix", "nt"):
            os.name = fake
            # 不关心返回值（False 是合法答案），只关心**有没有抛异常**。
            assert isinstance(_named_pipe_available(), bool)
    finally:
        os.name = real_name

    # 非 Windows 必须**根本不碰** Listener：AF_PIPE 在那里不存在。
    calls: list[object] = []
    original = multiprocessing.connection.Listener

    def _spy(*args: object, **kwargs: object):
        calls.append(args)
        return original(*args, **kwargs)  # type: ignore[arg-type]

    multiprocessing.connection.Listener = _spy  # type: ignore[assignment]
    try:
        os.name = "posix"
        assert _named_pipe_available() is False
    finally:
        os.name = real_name
        multiprocessing.connection.Listener = original  # type: ignore[assignment]
    assert calls == [], f"非 Windows 平台不该尝试建命名管道，实际尝试了 {len(calls)} 次"
