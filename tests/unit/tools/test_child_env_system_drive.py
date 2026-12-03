r"""子进程环境必须补上 Windows shell 的盘符变量。

## 为什么

实测复现（2026-12-03）：父进程环境里没有 `SystemDrive` 时，
Windows 的 shell 把 `%SystemDrive%\ProgramData\...\Caches` 当成**相对路径**展开，
于是在**子进程 cwd**（=仓库根）生成一个字面名为 `%SystemDrive%` 的目录：

    %SystemDrive%/ProgramData/Microsoft/Windows/Caches/cversions.2.db

★ 跑一次就多一个未跟踪目录，而它看起来像仓库自己的产物。

## 修法

在 `tools/child_env.utf8_env()`（**所有子进程共用的入口**）里补齐。
只补**缺失**的；已有值的环境一字不改。

## 守卫（含反向断言）

- `SystemDrive` 缺失时必须被补上；
- **反向对照**：已有值时不得被改写；
- **反向对照**：不得改动 `os.environ`（它返回新字典）。
"""

from __future__ import annotations

import os
import sys

import pytest

from tools.child_env import utf8_env


def _lookup(env: dict[str, str], name: str) -> str | None:
    r"""不区分大小写地取环境变量。

    ★★ 必须这么取（实测踩到）：Windows 上 `os.environ` 的键是**大写**存的
    （`SYSTEMDRIVE`），而 `utf8_env()` 返回的是**普通 dict**（不再不区分大小写）。
    用 `env.get("SystemDrive")` 去取一个 `SYSTEMDRIVE` 键会得 `None` —— 那不是实现错，是取法错。

    Windows 环境块本身不区分大小写，所以子进程侧能正常找到。
    """
    for key, value in env.items():
        if key.casefold() == name.casefold():
            return value
    return None


@pytest.mark.skipif(sys.platform != "win32", reason="Windows shell 变量仅在 Windows 上有意义")
def test_system_drive_is_filled_when_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    """★ 缺失时必须被补上。"""
    monkeypatch.delenv("SystemDrive", raising=False)
    monkeypatch.setenv("SystemRoot", "Q:\\Windows")
    assert _lookup(utf8_env(), "SystemDrive") == "Q:", "SystemDrive 未被补上"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows shell 变量仅在 Windows 上有意义")
def test_existing_value_is_preserved(monkeypatch: pytest.MonkeyPatch) -> None:
    """★ 反向对照：已有值时不得改写。"""
    monkeypatch.setenv("SystemDrive", "Z:")
    assert _lookup(utf8_env(), "SystemDrive") == "Z:"


def test_os_environ_is_not_mutated(monkeypatch: pytest.MonkeyPatch) -> None:
    """★ 反向对照：`utf8_env()` 返回新字典，不得污染进程环境。"""
    monkeypatch.delenv("SystemDrive", raising=False)
    before = dict(os.environ)
    utf8_env()
    assert dict(os.environ) == before, "本函数不得改动 os.environ"
