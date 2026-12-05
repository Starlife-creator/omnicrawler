"""A-P1-2：沙箱裁决矩阵、spawn 前置接线与 fail-closed 拒载直接单测。

真实 Landlock/seccomp/AppContainer/Job Object/Seatbelt 包装待对应平台 CI 验证，
本文件只覆盖裁决纯逻辑与 spawn 前置接线口径，不伪装 OS 隔离已完成。
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from omnicrawler.plugins import plugin_sandbox
from omnicrawler.plugins.plugin_os_sandbox import (
    SandboxProbe,
    confinement_argv_prefix,
    resolve_sandbox_mode,
)


def test_escape_switch_returns_none_with_subprocess_boundary_reason() -> None:
    mode, reason = resolve_sandbox_mode(sandbox_escape=True)
    assert mode == "none"
    assert "逃生开关" in reason


def test_available_full_backend_resolves_to_os_mode() -> None:
    probe = SandboxProbe(True, "landlock", "内核 ≥5.13")
    mode, reason = resolve_sandbox_mode(probe=probe)
    assert mode == "os"
    assert "landlock" in reason


def test_seccomp_only_requires_explicit_fallback_switch() -> None:
    probe = SandboxProbe(True, "seccomp_only", "userns 受限")
    mode, reason = resolve_sandbox_mode(probe=probe)
    assert mode == "refuse"
    assert "E_UNSUPPORTED_ENV" in reason

    mode, reason = resolve_sandbox_mode(probe=probe, allow_restricted_token_fallback=True)
    assert mode == "degraded"
    assert "seccomp_only" in reason


def test_unavailable_probe_fails_closed_without_fallback() -> None:
    probe = SandboxProbe(False, "none", "内核过低")
    mode, reason = resolve_sandbox_mode(probe=probe)
    assert mode == "refuse"
    assert "E_UNSUPPORTED_ENV" in reason


def test_confinement_prefix_is_empty_skeleton_pending_platform_ci() -> None:
    assert confinement_argv_prefix("none", "") == []
    assert confinement_argv_prefix("degraded", "seccomp_only") == []
    assert confinement_argv_prefix("os", "landlock") == []


def test_os_reason_describes_platform_launcher_not_argv_prefix() -> None:
    """OS 后端在启动路径安装，不用 shell 前缀伪装隔离。"""
    for backend in ("landlock", "seatbelt"):
        mode, reason = resolve_sandbox_mode(probe=SandboxProbe(True, backend, "探测可用"))
        assert mode == "os"
        assert "启用" in reason


def test_appcontainer_probe_is_degraded_not_os() -> None:
    """★ 第 41 条：Windows 探测到 AppContainer 导出**不再**报 os 档。

    反向断言：把 plugin_os_sandbox 的 appcontainer 分支改回 return "os"
    会让本用例红 —— 它是 fail-closed 判据的独立守卫，
    不会被「让真实 spawn 用例显式开降级档」绕过。
    """
    probe = SandboxProbe(True, "appcontainer", "探测可用")
    mode, reason = resolve_sandbox_mode(probe=probe)
    assert mode == "refuse"
    assert "E_UNSUPPORTED_ENV" in reason
    assert "未接线" in reason
    # 判据是**宣称句式**（landlock/seatbelt 用的 "OS 沙箱启用: <backend>"），
    # 不是裸的「启用」二字 —— refuse 文案里「从未启用过 OS 沙箱」是如实说明。
    assert "OS 沙箱启用" not in reason, "不得声称 OS 沙箱已启用"


def test_appcontainer_degraded_only_with_explicit_switch() -> None:
    """给了开关才放行，且降级档不设 OS 沙箱哨兵（见 spawn 路径断言）。"""
    probe = SandboxProbe(True, "appcontainer", "探测可用")
    mode, reason = resolve_sandbox_mode(
        probe=probe, allow_restricted_token_fallback=True
    )
    assert mode == "degraded"
    assert "未接线" in reason
    assert "Job Object" in reason
    # 零实现的隔离层不许出现在文案里
    assert "受限令牌+Low IL 降级档" not in reason


def _session(tmp_path: Path, **kwargs: object) -> plugin_sandbox.PluginSubprocessSession:
    root = tmp_path / "probe"
    root.mkdir()
    return plugin_sandbox.PluginSubprocessSession(root, "probe", **kwargs)  # type: ignore[arg-type]


def test_session_refuses_to_spawn_when_mode_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        plugin_sandbox, "resolve_sandbox_mode",
        lambda **_kwargs: ("refuse", "E_UNSUPPORTED_ENV: 沙箱不可用"),
    )
    session = _session(tmp_path)
    with pytest.raises(RuntimeError, match="E_UNSUPPORTED_ENV"):
        session.start()
    assert session.sandbox_mode == "refuse"


def test_session_records_decision_and_invokes_popen_with_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        plugin_sandbox, "resolve_sandbox_mode",
        lambda **_kwargs: ("none", "逃生开关开启"),
    )
    monkeypatch.setattr(
        plugin_sandbox.plugin_backend, "resolve_backend_command",
        lambda: (["python", "-I", "-S", "plugin_subprocess.py"], 30.0),
    )
    fake_popen = MagicMock()
    fake_popen.return_value.poll.return_value = 0  # 视为已退出，end() 不发 session.end
    monkeypatch.setattr(plugin_sandbox.subprocess, "Popen", fake_popen)

    session = _session(tmp_path, sandbox_escape=True)
    session.start()
    assert session.sandbox_mode == "none"
    argv = fake_popen.call_args.args[0]
    assert argv[:3] == ["python", "-I", "-S"]
    session.end()


def test_darwin_launcher_prefixes_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnicrawler.plugins import plugin_unix_enforcement

    monkeypatch.setattr(plugin_sandbox.sys, "platform", "darwin")
    monkeypatch.setattr(
        plugin_sandbox, "resolve_sandbox_mode",
        lambda **_kwargs: ("os", "Seatbelt 启用"),
    )
    monkeypatch.setattr(
        plugin_sandbox.plugin_backend, "resolve_backend_command",
        lambda: (["python", "-I", "-S", "plugin_subprocess.py"], 30.0),
    )
    fake_popen = MagicMock()
    fake_popen.return_value.poll.return_value = 0
    monkeypatch.setattr(plugin_sandbox.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(
        plugin_unix_enforcement, "darwin_launch",
        lambda command, **kwargs: ["sandbox-exec", "-p", "profile", *command],
    )

    session = _session(tmp_path)
    session.start()
    assert fake_popen.call_args.args[0][:3] == ["sandbox-exec", "-p", "profile"]
    session.end()


def test_linux_parent_precompiles_helper_into_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnicrawler.plugins import plugin_unix_enforcement

    monkeypatch.setattr(plugin_sandbox.sys, "platform", "linux")
    monkeypatch.setattr(
        plugin_sandbox, "resolve_sandbox_mode",
        lambda **_kwargs: ("os", "Landlock 启用"),
    )
    monkeypatch.setattr(
        plugin_sandbox.plugin_backend, "resolve_backend_command",
        lambda: (["python", "-I", "-S", "plugin_subprocess.py"], 30.0),
    )
    helper = SimpleNamespace(__file__=str(tmp_path / "helper.cpython-312.so"))
    monkeypatch.setattr(plugin_unix_enforcement, "_native_helper", lambda: helper)
    monkeypatch.setattr(plugin_unix_enforcement, "_standard_library_roots", lambda: [])
    fake_popen = MagicMock()
    fake_popen.return_value.poll.return_value = 0
    monkeypatch.setattr(plugin_sandbox.subprocess, "Popen", fake_popen)

    session = _session(tmp_path)
    session.start()
    assert fake_popen.call_args.kwargs["env"]["OMNICRAWL_LANDLOCK_HELPER"] == helper.__file__
    session.end()
