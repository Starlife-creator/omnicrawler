"""测试进程本身**不得**被施加 Job Object / rlimit 限额（回归守卫）。

## 这个文件守的是什么（2026-11-29 真实事故）

接线 ``subprocess_memory_mb`` 时，我在测试里**就地**调用了
``_apply_windows_job_object()`。那个函数把**当前进程**加入一个有内存上限、
且**不可撤销**的 Job（句柄故意不关，否则限额立刻失效）。

后果不是一条测试红，而是**整轮测试被毁**：

- 运行器被永久限制在 512 MB；
- 跑到约 53% 开始 ``RuntimeError: can't start new thread``（线程栈要地址空间），
  随即大面积失败；
- 收尾钩子起子进程时崩掉，一次本该全绿的跑只剩 traceback。

而当时的失败信息里**没有一处**提到 Job Object —— 定位靠的是
「CPU 冻住、无子进程、回头看这轮改了什么碰进程级资源」。

## 判据

本测试进程的地址空间必须**仍然宽裕**（能分配 600 MB 且不 OOM）。
如果任何人（包括我）再次把 ``_apply_windows_job_object`` 写进测试主体，
这条会立刻红 —— 而且**比那次的症状早得多、指向明确得多**。
"""

from __future__ import annotations

import sys

import pytest


@pytest.mark.skipif(sys.platform != "win32", reason="Job Object 仅 Windows")
def test_runner_process_is_not_memory_capped() -> None:
    """能在本进程里分配 600 MB ⇒ 说明没有任何 Job/rlimit 限制泄漏进来。"""
    blob = bytearray(600 * 1024 * 1024)
    assert len(blob) == 600 * 1024 * 1024
    del blob
