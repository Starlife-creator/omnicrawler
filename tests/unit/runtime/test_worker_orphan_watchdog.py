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

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows 命名管道路径才有此历史形态")


def _named_pipe_available() -> bool:
    """能否**真的建一个命名管道**。受限沙箱里 `CreateNamedPipe` 会抛 WinError 5。

    2026-11-30 实测：在只读 / 受限沙箱里 worker 一起步就
    `PermissionError: [WinError 5]`（`multiprocessing.connection.Listener.accept`），
    于是断言 `watchdog 生效前不应退出` 直接失败 —— 那是**环境禁止命名管道**，
    不是 watchdog 坏了。生产环境（普通用户态）不存在这个限制，CI 上正常通过。
    """
    import multiprocessing.connection
    import threading

    address = rf"\\.\pipe\omnicrawler-probe-{os.getpid()}"
    try:
        listener = multiprocessing.connection.Listener(address, family="AF_PIPE")
    except OSError:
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
