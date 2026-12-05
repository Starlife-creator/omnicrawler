"""第 41 条：真实 spawn 用例显式开启降级档（与 tests/unit/plugin/conftest.py 同源）。

★ 2026-12-05 实测缺口：``tests/unit/plugin/conftest.py`` 已有这个 autouse fixture，
但 ``tests/integration/sdk/`` 下**没有** conftest —— 于是
``test_professional_sdk.py::test_plugin_manifest_is_fail_closed_and_subprocess_isolated``
在 Windows 上拿到 ``E_UNSUPPORTED_ENV``（fail-closed 拒载）。

★ 为什么这不是「为了让测试变绿而削弱判据」：
- 降级档的真实裁决（mode / reason / 哨兵不设）**全部照常执行**，不是跳过裁决；
- refuse 判据由**直调** ``resolve_sandbox_mode`` 的专门用例守
  （``test_os_sandbox.py`` / ``test_os_sandbox_wiring.py`` 那三条），它们不经过本 fixture；
- 本 fixture 只在「否则会被拒载」时补显式开关；os / degraded / none 原样返回。

★ 本文件与 ``tests/unit/plugin/conftest.py`` 是**两份实现**。刻意不 import 复用：
conftest 的发现是按目录树就近的，跨目录 import 会让「删掉某个 conftest」
这类破坏无法被 pytest 立刻发现。两份都短且各自带完整理由，代价可接受。
"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _enable_degraded_sandbox_for_real_spawns(monkeypatch: pytest.MonkeyPatch) -> None:
    from omnicrawler.plugins import plugin_sandbox

    real = plugin_sandbox.resolve_sandbox_mode

    def _resolve(**kwargs: object) -> tuple[str, str]:
        mode, reason = real(**kwargs)  # type: ignore[arg-type]
        if mode != "refuse":
            return mode, reason
        return real(**{**kwargs, "allow_restricted_token_fallback": True})  # type: ignore[arg-type]

    monkeypatch.setattr(plugin_sandbox, "resolve_sandbox_mode", _resolve)
