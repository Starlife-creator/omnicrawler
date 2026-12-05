"""Phase 2a D2/D3：OS 沙箱抽象层契约测试（探测 + fail-closed 裁决）。"""

from __future__ import annotations

import os
import sys

import pytest

from omnicrawler.plugins import plugin_os_sandbox as sandbox
from omnicrawler.plugins.plugin_os_sandbox import SandboxProbe

pytestmark = pytest.mark.plugin_contract


def test_probe_returns_result_on_current_platform() -> None:
    probe = sandbox.probe_os_sandbox()
    assert isinstance(probe, SandboxProbe)
    assert probe.backend in (
        "appcontainer", "restricted_token", "landlock", "seccomp_only", "seatbelt", "none"
    )
    assert isinstance(probe.detail, str) and probe.detail


def test_sandbox_escape_disables_os_sandbox_keeps_subprocess() -> None:
    """逃生开关：OS 沙箱关闭但保留 -I -S 子进程边界（语义区分）。"""
    mode, reason = sandbox.resolve_sandbox_mode(sandbox_escape=True)
    assert mode == "none"
    assert "sandbox_escape" in reason


def test_linux_probe_requires_real_abi(monkeypatch: pytest.MonkeyPatch) -> None:
    """内核版本足够但 Landlock 被禁用时必须拒绝加载，而非在 spawn 后崩溃。"""
    monkeypatch.setattr(
        "omnicrawler.plugins.plugin_unix_enforcement.linux_capability", lambda: False
    )
    monkeypatch.setattr(
        os, "uname", lambda: os.uname_result(("Linux", "host", "6.8.0", "v", "x86_64")),
        raising=False,
    )
    probe = sandbox._probe_linux()
    assert probe.available is False
    assert "ABI 不可用" in probe.detail
    assert sandbox.resolve_sandbox_mode(probe=probe)[0] == "refuse"


def test_os_sandbox_enabled_when_probe_ok() -> None:
    """真正的 OS 沙箱后端（Landlock/Seatbelt）才拿得到 os 档。"""
    for backend in ("landlock", "seatbelt"):
        probe = SandboxProbe(True, backend, "ok")
        mode, reason = sandbox.resolve_sandbox_mode(probe=probe)
        assert mode == "os", backend
        assert backend in reason


def test_windows_appcontainer_probe_never_reports_os_mode() -> None:
    """★ 第 41 条核心判据：探测到 AppContainer 导出**不得**再报 os 档。

    修复前这里返回 ("os", "…未接线…") —— mode 声称「OS 沙箱已启用」而 reason
    说「未接线」，spawn 路径还据此给子进程设 OS 沙箱哨兵并走 info 日志。
    AppContainer 只做导出探测（无 profile/ACL/回收），受限令牌/Low IL 零实现，
    所以 Windows 上不存在 os 档。

    反向断言：把 appcontainer 分支改回 return "os" 会让本用例红。
    """
    probe = SandboxProbe(True, "appcontainer", "AppContainer API 可用")
    mode, reason = sandbox.resolve_sandbox_mode(probe=probe)
    assert mode == "refuse", "Windows 探测可用不等于 OS 沙箱已启用"
    assert sandbox.E_UNSUPPORTED_ENV in reason
    # 必须说清「为什么」而不是「请联系管理员」
    assert "未接线" in reason
    assert "AppContainer" in reason


def test_windows_refuse_reason_is_actionable() -> None:
    """拒载文案必须可照抄：给出确切配置键 + 它保留了什么边界。"""
    probe = SandboxProbe(True, "appcontainer", "AppContainer API 可用")
    mode, reason = sandbox.resolve_sandbox_mode(probe=probe)
    assert mode == "refuse"
    assert "allow_degraded_sandbox" in reason, "必须给出可照抄的配置键"
    assert "sandbox_escape" in reason, "必须给出另一条出路"
    assert "-I -S" in reason, "必须说清仍保留的导入隔离"
    assert "Job Object" in reason, "必须说清仍保留的内存上限"
    assert "如实降档" in reason, "必须说明这不是新增风险"


def test_windows_degraded_requires_explicit_switch() -> None:
    """显式开关才放行，且降级档文案不得宣称任何 OS 级隔离。"""
    probe = SandboxProbe(True, "appcontainer", "AppContainer API 可用")
    mode, reason = sandbox.resolve_sandbox_mode(
        probe=probe, allow_restricted_token_fallback=True
    )
    assert mode == "degraded"
    assert "未接线" in reason
    assert "子进程" in reason and "-I -S" in reason and "Job Object" in reason
    # 零实现的隔离层不许再出现在文案里
    assert "受限令牌+Low IL 降级档" not in reason


def test_degraded_requires_explicit_flag() -> None:
    """降级档（seccomp_only）未显式开启 → fail-closed 拒载。"""
    probe = SandboxProbe(True, "seccomp_only", "降级档")
    mode, _ = sandbox.resolve_sandbox_mode(probe=probe, allow_restricted_token_fallback=False)
    assert mode == "refuse"

    mode, reason = sandbox.resolve_sandbox_mode(probe=probe, allow_restricted_token_fallback=True)
    assert mode == "degraded"
    assert "降级档显式开启" in reason


def test_unavailable_refuses_fail_closed() -> None:
    """沙箱不可用且未开降级/逃生 → refuse（E_UNSUPPORTED_ENV 语义）。"""
    probe = SandboxProbe(False, "none", "AC 缺失")
    mode, reason = sandbox.resolve_sandbox_mode(probe=probe, allow_restricted_token_fallback=False)
    assert mode == "refuse"
    assert sandbox.E_UNSUPPORTED_ENV in reason
    assert "audit --report" in reason  # 拒载引导回传通道（第 71 轮）


def test_windows_restricted_token_fallback_needs_explicit_flag() -> None:
    """Windows AC 缺失：受限令牌降级档需显式开关。"""
    probe = SandboxProbe(False, "none", "AC 缺失")
    if sys.platform == "win32":
        mode, reason = sandbox.resolve_sandbox_mode(
            probe=probe, allow_restricted_token_fallback=True
        )
        assert mode == "degraded"
        assert "受限令牌" in reason
    else:
        mode, _ = sandbox.resolve_sandbox_mode(probe=probe, allow_restricted_token_fallback=True)
        # 非 Windows 无受限令牌降级档 → 仍 refuse
        assert mode == "refuse"


def test_unsupported_range_flagged() -> None:
    """内核过低（非受支持范围）→ supported_range=False。"""
    probe = SandboxProbe(False, "none", "内核 3.10", supported_range=False)
    assert probe.supported_range is False
    mode, reason = sandbox.resolve_sandbox_mode(probe=probe)
    assert mode == "refuse"


@pytest.mark.skipif(sys.platform != "win32", reason="真实 AppContainer 导出只在 Windows 上可探")
def test_windows_probe_does_not_confuse_availability_with_verified_sandbox() -> None:
    """能探测 AppContainer API 不等于已具备安全的 Python 运行与回收边界。

    探测事实（backend/available）保持不变 —— 那是真的；变的是**裁决**：
    不再因为探测可用就报 os 档。
    """
    probe = sandbox.probe_os_sandbox()
    assert probe.backend == "appcontainer", probe.detail
    assert probe.available is True
    mode, reason = sandbox.resolve_sandbox_mode()
    assert mode == "refuse"
    assert "未接线" in reason
    assert "OS 沙箱启用" not in reason


class _FakeApi:
    """记录 ctypes 签名声明与实参的假 kernel32（句柄/地址在这里只是标记值）。"""

    def __init__(self, resolved: tuple[bytes, ...]) -> None:
        self._resolved = resolved
        self.LoadLibraryW = _FakeFunction(lambda name: 0x7FF6_1234_5678)
        self.GetProcAddress = _FakeFunction(
            lambda module, symbol: 0x7FF6_9ABC_0000 if symbol in self._resolved else 0
        )
        self.FreeLibrary = _FakeFunction(lambda module: 1)


class _FakeFunction:
    def __init__(self, impl) -> None:
        self._impl = impl
        self.restype = None
        self.argtypes = None
        self.calls: list[tuple] = []

    def __call__(self, *args):
        self.calls.append(args)
        return self._impl(*args)


def _install_fake_kernel32(monkeypatch: pytest.MonkeyPatch, resolved: tuple[bytes, ...]) -> _FakeApi:
    import ctypes

    fake = _FakeApi(resolved)
    windll = type("_Windll", (), {"kernel32": fake})()
    monkeypatch.setattr(ctypes, "windll", windll, raising=False)
    return fake


def test_windows_probe_reads_pointer_sized_handles_from_exporting_module(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """锁定两处历史误判：导出模块写成 advapi32；句柄未按 c_void_p 声明而被截成 32 位。"""
    import ctypes

    fake = _install_fake_kernel32(monkeypatch, resolved=())
    probe = sandbox._probe_windows()
    assert fake.LoadLibraryW.calls == [(sandbox.AC_EXPORT_MODULE,)]
    assert fake.LoadLibraryW.restype is ctypes.c_void_p
    assert fake.GetProcAddress.restype is ctypes.c_void_p
    assert fake.GetProcAddress.argtypes == [ctypes.c_void_p, ctypes.c_char_p]
    assert probe.available is False


def test_windows_probe_requires_every_appcontainer_symbol(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """只解析到一半符号不得判可用（缺口写进 detail 供 audit 回传定位）。"""
    first = sandbox.AC_EXPORT_SYMBOLS[0].encode("ascii")
    missing = sandbox.AC_EXPORT_SYMBOLS[1]
    _install_fake_kernel32(monkeypatch, resolved=(first,))
    probe = sandbox._probe_windows()
    assert probe.available is False
    assert missing in probe.detail
