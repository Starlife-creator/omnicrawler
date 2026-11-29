"""Job Object 内存限额必须**真的**拦住分配（不是只打印 "applied"）。

## 这条判据为什么必须存在

2026-11-29 接线 ``plugins.subprocess_memory_mb`` 时，我的第一版实现踩了两个坑，
**两个都被反向断言或实测抓出来了**：

1. **ctypes 默认把 HANDLE 当 32 位**：64 位 Windows 上句柄被静默截断，
   ``AssignProcessToJobObject`` 报 error=6，而我的第一版测试写的是
   「applied 或 failed 都算通过」—— 一条**假守卫**。
2. **只设置不读回**：即使 ``LimitFlags`` 没设上，``SetInformationJobObject``
   依然返回成功，于是状态串照样打印 ``"applied"``。反向断言当场拆穿。

所以判据必须是**行为**：在受限 Job 里真分配一块超限内存，必须失败。

## 为什么只跑 Windows

Job Object 是 Win32 API；Unix 侧对应 ``RLIMIT_AS``，由
``test_subprocess_memory_limit`` 的子进程探针覆盖（那边会读回
``getrlimit`` 的真实值）。
"""

from __future__ import annotations

import sys

import pytest

from omnicrawler.plugins.plugin_subprocess import _apply_windows_job_object

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Job Object 仅 Windows")


def test_job_object_reports_applied() -> None:
    """状态串必须是 applied —— 不允许再出现「假装限额已生效」。"""
    status = _apply_windows_job_object(512)
    assert status == "applied:512MB", status


def test_job_object_rejects_nonsense_values() -> None:
    assert _apply_windows_job_object(0) == "disabled:memory_mb<=0"
    assert _apply_windows_job_object(-5) == "disabled:memory_mb<=0"


def test_job_object_actually_blocks_oversized_allocation() -> None:
    """**行为判据**：64 MB 的 Job 里分配 400 MB 必须 MemoryError。

    ★ 用独立子进程跑，避免污染本测试进程的 Job（一旦进程被加入 Job，
    它就永久受限，后续测试会莫名其妙 OOM）。
    """
    import subprocess
    import textwrap
    from pathlib import Path

    repo_root = Path(__file__).resolve().parents[3]
    script = textwrap.dedent(
        """
        import sys
        sys.path.insert(0, r"%s")
        from omnicrawler.plugins.plugin_subprocess import _apply_windows_job_object
        status = _apply_windows_job_object(64)
        assert status == "applied:64MB", status
        try:
            blob = bytearray(400 * 1024 * 1024)
        except MemoryError:
            print("BLOCKED")
        else:
            print(f"ALLOWED:{len(blob)}")
        """
    ) % (repo_root / "src")
    completed = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
    )
    output = (completed.stdout or "") + (completed.stderr or "")
    assert "BLOCKED" in output, f"64MB 的 Job 里分配 400MB 竟然成功了: {output[-500:]}"
