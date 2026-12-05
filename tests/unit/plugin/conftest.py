from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest


def _market_tools() -> Path | None:
    configured = os.environ.get("OMNICRAWL_MARKET_TOOLS", "").strip()
    if configured:
        candidate = Path(configured).resolve()
        if (candidate / "validate_submission.py").is_file():
            return candidate
        raise RuntimeError("OMNICRAWL_MARKET_TOOLS 未指向有效的 market/tools")
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / "OmniCrawler-market" / "tools"
        if (candidate / "validate_submission.py").is_file():
            return candidate
    return None


MARKET_TOOLS = _market_tools()
if MARKET_TOOLS is not None and str(MARKET_TOOLS) not in sys.path:
    sys.path.insert(0, str(MARKET_TOOLS))


# ---------------------------------------------------------------------------
# 第 41 条：真实 spawn 用例显式开启降级档（测试专用，不改生产默认）
# ---------------------------------------------------------------------------
#
# 为什么需要：Windows 在本版本**没有任何 OS 级隔离** —— AppContainer 只探测导出、
# 未接线，受限令牌/Low IL 零实现。因此 ``resolve_sandbox_mode`` 在 Windows 上一律
# 不再返回 ``os`` 档：不给 ``allow_degraded_sandbox`` 就是 ``refuse``（fail-closed）。
# 本目录里几十条用例要**真的 spawn 子进程**（隔离生效性、崩溃回收、内存上限、
# 契约 2 端到端…），它们与「沙箱档位」无关，却会被这条 fail-closed 判据挡在 spawn 之前。
#
# 这里让 spawn 路径**显式开启降级档**：降级档的真实裁决（mode/reason/哨兵不设）
# 全部照常执行，不是跳过裁决。
#
# ★ 这不是把 fail-closed 判据绕过去：refuse 判据由**直调**
#   ``plugin_os_sandbox.resolve_sandbox_mode`` 的专门用例守
#   （test_os_sandbox.py::test_windows_appcontainer_probe_never_reports_os_mode、
#    test_os_sandbox_wiring.py::test_appcontainer_probe_is_degraded_not_os、
#    test_os_sandbox_wiring.py::test_session_refuses_to_spawn_when_mode_refused），
#   它们不经过本 fixture —— 把 appcontainer 分支改回 ``return "os"`` 会让前两条红。
@pytest.fixture(autouse=True)
def _enable_degraded_sandbox_for_real_spawns(monkeypatch: pytest.MonkeyPatch) -> None:
    from omnicrawler.plugins import plugin_sandbox

    real = plugin_sandbox.resolve_sandbox_mode

    def _resolve(**kwargs: object) -> tuple[str, str]:
        mode, reason = real(**kwargs)  # type: ignore[arg-type]
        if mode != "refuse":
            return mode, reason
        # 只在「否则会被拒载」时补上显式开关；os / degraded / none 原样返回。
        return real(**{**kwargs, "allow_restricted_token_fallback": True})  # type: ignore[arg-type]

    monkeypatch.setattr(plugin_sandbox, "resolve_sandbox_mode", _resolve)
