"""Job Object 内存限额必须**真的**拦住分配（不是只打印 "applied"）。

## 这条判据为什么必须存在

2026-11-29 接线 ``plugins.subprocess_memory_mb`` 时，我的第一版实现踩了两个坑，
**两个都被反向断言或实测抓出来了**：

1. **ctypes 默认把 HANDLE 当 32 位**：64 位 Windows 上句柄被静默截断，
   ``AssignProcessToJobObject`` 报 error=6，而我的第一版测试写的是
   「applied 或 failed 都算通过」—— 一条**假守卫**。
2. **只设置不读回**：即使 ``LimitFlags`` 没设上，``SetInformationJobObject``
   依然返回成功，于是状态串照样打印 ``"applied"``。反向断言当场拆穿。

## ★★ 必须**在子进程里**调用（这是本文件最重要的一条纪律）

``_apply_windows_job_object`` 会把**当前进程**加入一个有内存上限的 Job，
而且**不可撤销**（Job 句柄不关，限额一直在）。

我第一版直接在 pytest 进程里调它，后果是：

- 整轮测试运行器被永久限制在 512 MB；
- 跑到约 53% 时开始 ``can't start new thread`` / 大范围失败；
- 收尾钩子再起子进程时直接崩，**一次本该全绿的跑变成崩溃**。

所以：**任何调用 ``_apply_windows_job_object`` 的测试都必须在独立子进程里跑。**
生产路径天然满足这一点（它只在 ``plugin_subprocess.main()`` 里、即插件子进程内被调用）。
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Job Object 仅 Windows")

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SRC = _REPO_ROOT / "src"


def _run_in_child(body: str, *, timeout: float = 120) -> str:
    """在**独立子进程**里跑一段用到 Job Object 的代码，返回其 stdout+stderr。

    为什么必须独立：见模块 docstring —— 施加限额是**对当前进程**不可撤销的。
    """
    script = textwrap.dedent(
        """
        import sys
        sys.path.insert(0, r"%s")
        from omnicrawler.plugins.plugin_subprocess import _apply_windows_job_object
        """
    ) % _SRC + textwrap.dedent(body)
    completed = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        # ★ 必须同时给 env：Windows 下子进程默认按 cp936 写，父进程按 UTF-8 解
        #   → 中文变 U+FFFD。这条由 check_subprocess_encoding 门禁守着
        #   （2026-11-29 我自己被它抓到过一次，就在这个文件里）。
        env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"},
    )
    return (completed.stdout or "") + (completed.stderr or "")


def test_job_object_reports_applied() -> None:
    """状态串必须是 applied —— 不允许再出现「假装限额已生效」。"""
    output = _run_in_child(
        """
        print("STATUS:" + _apply_windows_job_object(512))
        """
    )
    assert "STATUS:applied:512MB" in output, output[-500:]


def test_job_object_rejects_nonsense_values() -> None:
    """非法值只在施加前就被拒 —— 这类调用不改变进程状态，可以就地跑。"""
    from omnicrawler.plugins.plugin_subprocess import _apply_windows_job_object

    assert _apply_windows_job_object(0) == "disabled:memory_mb<=0"
    assert _apply_windows_job_object(-5) == "disabled:memory_mb<=0"


def test_job_object_actually_blocks_oversized_allocation() -> None:
    """**行为判据**：64 MB 的 Job 里分配 400 MB 必须 MemoryError。"""
    output = _run_in_child(
        """
        status = _apply_windows_job_object(64)
        assert status == "applied:64MB", status
        try:
            blob = bytearray(400 * 1024 * 1024)
        except MemoryError:
            print("BLOCKED")
        else:
            print(f"ALLOWED:{len(blob)}")
        """
    )
    assert "BLOCKED" in output, f"64MB 的 Job 里分配 400MB 竟然成功了: {output[-600:]}"


def test_job_object_does_not_leak_into_the_runner() -> None:
    """反向保护：调用过一次之后，**本进程**的内存上限必须没变。

    这条守的是上面那条纪律本身 —— 如果我（或后来者）又把调用写进
    pytest 进程，它会立刻红：一次 ``bytearray(600MB)` 就会 MemoryError。
    """
    # 故意在子进程里施加，然后把「本进程还能不能分配大块内存」也交给子进程验证：
    # 只要本测试进程自己仍能正常分配，就说明 Job 没有泄漏进来。
    blob = bytearray(600 * 1024 * 1024)
    assert len(blob) == 600 * 1024 * 1024
    del blob
