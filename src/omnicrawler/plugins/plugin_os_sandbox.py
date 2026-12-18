"""OS 沙箱抽象层（Phase 2a D2/D3/D4）。

三平台统一语义（方案第 25 轮）：沙箱后端全部为系统内置 API + 宿主内
ctypes/pywin32，零外部依赖、零安装动作——与"桌面单机、便携零依赖"定位一致。

后端策略（fail-closed，不静默降级）：
- Windows：**没有 OS 级隔离**。AppContainer 只做了导出探测、未接线（无 profile 创建 /
  ACL / 回收）；受限令牌 + Low IL **零实现**（全仓无 CreateRestrictedToken /
  SetTokenInformation / TokenIntegrityLevel 调用点）。因此 Windows 一律降为
  degraded 档，且**须显式开关**（plugins.allow_degraded_sandbox）；不给开关 →
  E_UNSUPPORTED_ENV 拒载。degraded 档的实际边界 = 子进程 + `-I -S` 导入隔离
  + Job Object 内存上限。
- Linux：unshare + seccomp + Landlock（内核 ≥5.13）→ seccomp-only（显式开关）
  → bwrap 后备 → 内核过低 fail-closed
- macOS：sandbox-exec / Seatbelt profile（系统内置）

探测以能力为准而非纯版本号（backport 探测到即可用）；每次 spawn 前置探测，
结果入审计。逃生开关 sandbox_escape 仅关闭 OS 沙箱层，保留 -I -S 子进程边界。
"""

from __future__ import annotations

import logging
import sys
from dataclasses import dataclass

LOGGER = logging.getLogger(__name__)

E_UNSUPPORTED_ENV = "E_UNSUPPORTED_ENV"


@dataclass(frozen=True, slots=True)
class SandboxProbe:
    """沙箱可用性探测结果（plugins audit + spawn 前置共用）。"""

    available: bool
    backend: str  # appcontainer | restricted_token | landlock | seccomp_only | seatbelt | none
    detail: str
    # 受支持范围判定（第 68 轮收窄）：Win10 22H2+/Win11、内核 ≥5.13 主流发行版
    supported_range: bool = True


# 这两个导出只在 userenv.dll（advapi32/kernel32/ntdll/ole32 实测均无）；模块与符号名
# 写成常量，便于跨平台用例锁定"查对了导出模块"这条口径。
AC_EXPORT_MODULE = "userenv.dll"
AC_EXPORT_SYMBOLS = (
    "CreateAppContainerProfile",
    "DeriveAppContainerSidFromAppContainerName",
)


def _probe_windows() -> SandboxProbe:
    """Windows：AppContainer API 存在性探测（GetProcAddress 精确判定）。"""
    try:
        import ctypes

        k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]  # Windows 专属 API
        # HMODULE 与函数地址都是 64 位指针：不设 c_void_p 会按默认 c_int 截断，
        # 截断后的句柄传给 GetProcAddress 恒失败 ⇒ 探测恒为"缺失"。
        k32.LoadLibraryW.restype = ctypes.c_void_p
        k32.LoadLibraryW.argtypes = [ctypes.c_wchar_p]
        k32.GetProcAddress.restype = ctypes.c_void_p
        k32.GetProcAddress.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
        k32.FreeLibrary.argtypes = [ctypes.c_void_p]
        module = k32.LoadLibraryW(AC_EXPORT_MODULE)
        if not module:
            return SandboxProbe(False, "none", f"{AC_EXPORT_MODULE} 加载失败")
        try:
            missing = [
                name
                for name in AC_EXPORT_SYMBOLS
                if not k32.GetProcAddress(module, name.encode("ascii"))
            ]
        finally:
            k32.FreeLibrary(module)
        if not missing:
            return SandboxProbe(
                True, "appcontainer", f"AppContainer API 可用（{AC_EXPORT_MODULE} 导出）"
            )
        return SandboxProbe(
            False,
            "none",
            f"AppContainer API 缺失（{AC_EXPORT_MODULE} 无 {'、'.join(missing)}——"
            "受支持范围异常，Win10 22H2+/Win11 应内置；"
            "请运行 plugins audit --report 反馈环境）",
        )
    except Exception as exc:  # noqa: BLE001 - 探测失败按不可用处理（fail-closed）
        return SandboxProbe(False, "none", f"探测异常: {exc}")


def _probe_linux() -> SandboxProbe:
    """探测实际 Landlock ABI，不把内核版本当作可用性证明。"""
    try:
        import os

        from omnicrawler.plugins.plugin_unix_enforcement import LANDLOCK_NETWORK_MIN_ABI, linux_capability

        if linux_capability():
            return SandboxProbe(
                True, "landlock",
                f"Linux 严格隔离前置可用（Landlock ABI ≥ {LANDLOCK_NETWORK_MIN_ABI}、"
                "seccomp 查询可用；未启动插件）",
            )
        release = os.uname().release  # type: ignore[attr-defined]  # Unix 专属 API
        major, minor = (int(part) for part in release.split(".")[:2])
        return SandboxProbe(
            False, "none",
            f"Linux 严格隔离前置不满足（Landlock ABI 不可用或低于 {LANDLOCK_NETWORK_MIN_ABI}，"
            "或 seccomp 查询不可用；未启动插件）",
            supported_range=(major, minor) >= (5, 13),
        )
    except Exception:  # noqa: BLE001
        return SandboxProbe(False, "none", "Linux 严格隔离前置探测失败；未启动插件", supported_range=False)


def _probe_darwin() -> SandboxProbe:
    """macOS：sandbox-exec 存在性（系统内置）。"""
    import shutil

    if shutil.which("sandbox-exec"):
        return SandboxProbe(True, "seatbelt", "sandbox-exec (Seatbelt) 可用")
    return SandboxProbe(False, "none", "sandbox-exec 缺失")


def probe_os_sandbox() -> SandboxProbe:
    """当前平台沙箱可用性探测（纯探测，无副作用）。"""
    if sys.platform == "win32":
        return _probe_windows()
    if sys.platform.startswith("linux"):
        return _probe_linux()
    if sys.platform == "darwin":
        return _probe_darwin()
    return SandboxProbe(False, "none", f"未知平台 {sys.platform}", supported_range=False)


def resolve_sandbox_mode(
    *,
    probe: SandboxProbe | None = None,
    sandbox_escape: bool = False,
    allow_restricted_token_fallback: bool = False,
) -> tuple[str, str]:
    """裁决沙箱运行模式（spawn 前置，结果入审计）。

    返回 (mode, reason)：
    - ("os", ...)     OS 沙箱可用，启用完整隔离（仅 Linux Landlock / macOS Seatbelt）
    - ("degraded", .) 降级档（seccomp-only / Windows 子进程边界，须显式开关）
    - ("none", ...)   逃生开关开启（保留 -I -S 子进程边界）
    - ("refuse", ...) fail-closed 拒载（映射 E_UNSUPPORTED_ENV）

    语义（方案 D2/D3）：OS 沙箱不可用时不静默降级——降级档必须显式开关；
    既无 OS 沙箱又未开降级/逃生 → refuse。
    """
    if sandbox_escape:
        return "none", "sandbox_escape 逃生开关开启（保留子进程边界，OS 沙箱关闭）"

    probe = probe or probe_os_sandbox()
    if probe.available:
        if probe.backend == "appcontainer":
            # ★ 2026-12-05：这里曾返回 ("os", "…未接线…") —— mode 声称「OS 沙箱已启用」，
            #   reason 却说「未接线」，自相矛盾；而 spawn 路径按 mode=="os" 给子进程设下
            #   OS 沙箱哨兵并走 info 级日志，于是「Windows 有 OS 沙箱」被一路传下去。
            #   事实：AppContainer 无任何实现（只探测导出），受限令牌/Low IL 亦零实现。
            #   故 Windows 一律 degraded，且必须显式开关 —— 不给开关就 fail-closed。
            if allow_restricted_token_fallback:
                return "degraded", (
                    "降级档显式开启（plugins.allow_degraded_sandbox）："
                    "AppContainer 探测可用但未接线；"
                    "当前实际边界 = 子进程 + `-I -S` 导入隔离 + Job Object 内存上限"
                )
            return "refuse", (
                f"{E_UNSUPPORTED_ENV}: Windows 无可用 OS 级隔离（{probe.detail}）——"
                "AppContainer 探测可用但未接线，受限令牌/Low IL 亦无实现。"
                "这是如实降档（不是新增风险）：本版本在 Windows 上从未启用过 OS 沙箱，"
                "此前返回的 \"os\" 档与实际边界不符。"
                "在此边界下运行契约 2 插件，请在配置文件加一行 "
                "plugins: {allow_degraded_sandbox: true} —— "
                "该键只放宽「OS 沙箱层」这一项要求，仍保留子进程边界 + `-I -S` 导入隔离 "
                "+ Job Object 内存上限（plugins.subprocess_memory_mb）。"
                "若要连 OS 沙箱层一并关闭（受信任环境），改用 plugins.sandbox_escape: true。"
                "仍无法启动时请运行 plugins audit --report 反馈环境"
                "（报告的 sandbox_detail 会写出本次实际裁决档位）"
            )
        if probe.backend in ("landlock", "seatbelt"):
            return "os", f"OS 沙箱启用: {probe.backend}（{probe.detail}）"
        # seccomp_only 属降级档，需显式开关
        if allow_restricted_token_fallback:
            return "degraded", f"降级档显式开启: {probe.backend}（{probe.detail}）"
        return "refuse", (
            f"{E_UNSUPPORTED_ENV}: 沙箱仅降级档可用而未显式开启（{probe.detail}）"
        )
    # AC 缺失：Windows 允许显式降级档。★ 受限令牌/Low IL 零实现，故文案只写实际边界，
    # 不再宣称一个不存在的隔离层。
    if allow_restricted_token_fallback and sys.platform == "win32":
        return "degraded", (
            "降级档显式开启（plugins.allow_degraded_sandbox）：AppContainer 不可用且未接线，"
            "受限令牌/Low IL 无实现；"
            "当前实际边界 = 子进程 + `-I -S` 导入隔离 + Job Object 内存上限"
        )
    return "refuse", (
        f"{E_UNSUPPORTED_ENV}: 沙箱不可用（{probe.detail}）——"
        "受支持范围: Win10 22H2+/Win11、内核 ≥5.13 主流发行版；"
        "请运行 plugins audit --report 反馈环境信息"
    )


def confinement_argv_prefix(mode: str, backend: str) -> list[str]:
    """兼容的诊断接口；平台隔离由 :mod:`plugin_sandbox` 的启动路径安装。

    Linux 在插件导入前安装 Landlock 文件/网络规则，macOS 使用 ``darwin_launch``；
    Windows **没有**任何 OS 级隔离接线（AppContainer 只探测导出，profile/ACL/回收均未实现），
    因此 Windows 根本到不了 ``mode == "os"``。它们都不是可以通过字符串参数安全拼接的
    前缀，因此本函数对实际平台保持空数组；不得将其存在解释为沙箱已验证。
    """
    if mode != "os":
        return []
    # - Linux: 已接线导入前 Landlock 文件/网络规则，非 argv 前缀。
    # - Windows: 不会走到这里（resolve_sandbox_mode 不再返回 "os"）；
    #   Job Object 内存上限由子进程经 OMNICRAWL_PLUGIN_MEMORY_MB 施加，与本函数无关。
    # - macOS: 已接线 sandbox-exec + Seatbelt 私有 profile。
    return []
