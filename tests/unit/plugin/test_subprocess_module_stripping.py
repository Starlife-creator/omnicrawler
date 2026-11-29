"""A-P2-4：子进程 sys.modules 裁剪纯函数与 in_process 信任目录裁决回归测试。"""
from __future__ import annotations

import sys
from pathlib import Path

from omnicrawler.plugins import plugin_router
from omnicrawler.plugins.plugin_subprocess import (
    BANNED_SUBPROCESS_MODULES,
    _apply_unix_enforcement,
    _apply_windows_job_object,
    strip_banned_modules,
)


def test_strip_banned_modules_removes_banned_and_keeps_safe() -> None:
    modules: dict[str, object] = {
        "os": object(),
        "os.path": object(),
        "subprocess": object(),
        "socket": object(),
        "ctypes": object(),
        "threading": object(),
        "json": object(),
        "sys": object(),
        "omnicrawler_sdk": object(),
    }
    removed = strip_banned_modules(modules)

    for banned in BANNED_SUBPROCESS_MODULES:
        assert banned not in modules
    assert "json" in modules and "sys" in modules and "omnicrawler_sdk" in modules
    assert set(removed) == {"os", "subprocess", "socket", "ctypes", "threading"}
    # 重复调用幂等：返回空列表、不残留
    assert strip_banned_modules(modules) == []


def test_strip_operates_on_passed_dict_without_global_side_effects() -> None:
    import sys

    before = set(sys.modules)
    strip_banned_modules(dict(sys.modules))  # 传拷贝：不触达宿主全局缓存
    assert set(sys.modules) == before


def test_sandbox_escape_does_not_compile_or_apply_os_confinement(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.delenv("OMNICRAWL_PLUGIN_SANDBOX", raising=False)

    def fail(*args, **kwargs) -> None:
        raise AssertionError("escape mode must not prepare the native helper")

    monkeypatch.setattr("pathlib.Path.exists", fail)
    _apply_unix_enforcement(str(tmp_path), "")


def test_trusted_local_dirs_parses_and_dedupes() -> None:
    dirs = plugin_router.trusted_local_dirs(
        {"trusted_local_dirs": ["/home/user/plugins", "", "/home/user/plugins", "  ./dev  "]}
    )
    assert dirs == ["/home/user/plugins", "./dev"]
    assert plugin_router.trusted_local_dirs({"trusted_local_dirs": "not-a-list"}) == []
    assert plugin_router.trusted_local_dirs(None) == []


def test_is_under_local_trusted_dir_positive_and_negative(tmp_path: Path) -> None:
    root = tmp_path / "trusted"
    plugin = root / "a" / "plugin.py"
    outside = tmp_path / "untrusted" / "plugin.py"
    dirs = [str(root)]
    assert plugin_router.is_under_local_trusted_dir(plugin, dirs) is True
    assert plugin_router.is_under_local_trusted_dir(outside, dirs) is False
    # fail-closed：空清单一律不允许进程内
    assert plugin_router.is_under_local_trusted_dir(plugin, []) is False


def test_decide_route_legacy_escape_hatch_returns_in_process_with_audit_reason() -> None:
    decision = plugin_router.decide_route(
        execution_mode="subprocess",
        runtime_backend=plugin_router.RUNTIME_BACKEND_LEGACY_IN_PROCESS,
    )
    assert decision.backend == "in_process"
    assert "legacy_in_process" in decision.reason
    assert decision.tier == "config"


def test_windows_job_object_guard_returns_unsupported_on_non_windows() -> None:
    """A-P3-14：非 Windows 平台不导入 ctypes、不触碰 Win32 API。

    ★ 2026-11-29 起 Windows 上**真的施加** Job Object 内存限额（此前只返回
    ``"skeleton_pending_windows_ci"`` 骨架串，等于插件子进程没有任何内存上限）。
    所以这里的断言从「返回骨架串」改成「返回一个可读的状态串」，并在 Windows 上
    要求它**要么真的施加成功、要么明确说明为什么失败** —— 不允许再出现
    「假装限额已生效」。
    """
    import sys

    status = _apply_windows_job_object(512)
    if sys.platform != "win32":
        assert status == "unsupported_platform"
        return
    # ★ 必须真的施加成功。第一版这里写的是「applied 或 failed 都算通过」——
    #   那是一条**假守卫**：ctypes 默认把 HANDLE 当 32 位而静默截断，
    #   AssignProcessToJobObject 报 error=6 时它仍然绿。真正的判据是 applied。
    assert status == "applied:512MB", f"Job Object 未生效: {status}"
