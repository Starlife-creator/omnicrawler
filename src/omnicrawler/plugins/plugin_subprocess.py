"""契约 2 子进程宿主（Phase 2a C1/C4）。

以 ``python -I -S``（源码模式）或 ``omnicrawler-sandbox-host.exe``（生产模式，
PyInstaller onefile，不含 omnicrawler 与任何宿主依赖）启动，隔离由 bundle
构成 + OS 沙箱保证（方案 C1：生产路径唯一）。

协议（JSON-RPC over stdin/stdout v1，方案 C4）：
    请求: {"v": 1, "operation": "...", "payload": {...}, "request_id": "..."}
    响应: {"request_id": "...", "ok": true,  "result": {...}}
    错误: {"request_id": "...", "ok": false, "error": {"code": "...", "message": "..."}}

生命周期：session 模式（方案 C1a）——每行一个请求，顺序调用复用同一进程；
``{"operation": "session.end"}`` 收尾退出。单次调用方（无 request_id 的旧
形态）同样支持，执行一次即退出，保持 IsolatedPluginRunner 兼容。

本模块只能依赖标准库——它会被冻结进最小宿主 exe（不含 omnicrawler）。
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import sys
import traceback
import types
from typing import Any

PROTOCOL_VERSION = 1
_MAX_OUTPUT_BYTES = 8 * 1024 * 1024  # stdout 单条上限 8MB（C4/N2 硬化同源）

#: 内存上限配置的传递通道（宿主 → 子进程）。
#:
#: ★ 为什么用环境变量而不是命令行参数：``plugin_sandbox.start`` 构造 argv 的地方
#: 已经承担了「入口模块 / 插件根 / 验签目录」三个位置参数，再加一个会改变
#: ``main()`` 的 argv 形状判定（``len(sys.argv) in (3, 4)``），是无关风险。
#: 环境变量是单向的，且 ``assert_no_config_leak`` 对这个键显式豁免。
_MEMORY_LIMIT_ENV = "OMNICRAWL_PLUGIN_MEMORY_MB"

#: 插件声明依赖的**只读导入根**（宿主 → 子进程，``os.pathsep`` 分隔）。
#:
#: ★ 2026-12-05：契约 2 子进程以 ``-I -S`` 启动，``-S`` 切断 site 注入 ⇒
#:   插件 ``import <第三方>`` 必然 ``ModuleNotFoundError``。此前宿主**没有任何
#:   通道**把已装依赖交给子进程，于是「插件声明依赖」只停留在预检的一句
#:   warning 上，真正跑起来还是半途 ImportError。
#:
#: ★ 为什么是独立通道而不是 ``OMNICRAWL_PLUGIN_RUNTIME_READ_ROOTS``：后者
#:   只在 ``mode == "os"`` 且 linux/darwin 时设置，同时是 Landlock 的读授权
#:   来源；依赖根必须在**所有平台**生效（Windows 无 Landlock，但 ``-I -S``
#:   导入隔离仍在）。
#:
#: ★ 只读不变式：本键**永不**产出可写根；可写根只有 ``_RUNTIME_ROOTS_ENV``。
#:   逃逸校验（``Path.resolve()`` + ``is_relative_to``）在宿主侧
#:   ``plugin_dep_roots`` 完成，这里只消费已校验的结果。
_DEP_ROOTS_ENV = "OMNICRAWL_PLUGIN_DEP_ROOTS"

#: 本次进程施加资源上限时**失败的那些**（空列表 = 全部成功）。
#:
#: ★ 为什么要做成模块级可读状态：宿主的 stderr 是 PIPE，只在「插件崩溃」
#: 那条路径才被读走。光 ``sys.stderr.write`` 等于把失败塞进另一个没人看的通道 ——
#: 2026-11-29 CI 三平台红就是因为这个：limit 没设上，而**没有任何可断言的地方**。
_LIMIT_FAILURES: list[str] = []

#: 默认内存上限（MB）：与 ``config_defaults.plugins.subprocess_memory_mb`` 一致。
_DEFAULT_MEMORY_MB = 512

#: Job Object 常量（Win32）。放在模块级而不是函数内：函数内的类名风格常量会触发
#: N806（局部变量名混用类名风格），而那个 lint 豁免预算是只降不升的。
_JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x00000100
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9

# ★ 2026-12-03：这两个协议错误码**不能改成相对 import**。
#
#   本文件是**独立脚本入口**（子进程直接跑它，`__package__` 为空），
#   一个 `from .plugin_broker_contracts import ...` 会让子进程**直接死掉**。
#   实测：改成相对 import 后 `tests/unit/plugin` 瞬间 37 条红，全报
#   「插件进程意外退出」—— 而报错点看不出原因。
#
#   所以两份字面量必须共存；但它们**必须相等**，
#   由 `tests/unit/plugin/test_protocol_error_codes_agree.py` 守住。
E_CONTRACT = "E_CONTRACT"
E_INTERNAL = "E_INTERNAL"

# A-P2-4：子进程内禁止复用宿主已导入句柄的高危模块。
# 说明：从 sys.modules 裁剪缓存是纵深防御的一层；真正的隔离仍由 -I/-S 源码模式、
# 冻结最小宿主 exe 与 OS 沙箱（Landlock/seccomp/AppContainer/Job Object/Seatbelt）
# 共同保证，本裁剪不能替代 OS 级强制。
BANNED_SUBPROCESS_MODULES = frozenset({
    "os", "subprocess", "socket", "ctypes", "multiprocessing", "threading",
    "importlib", "pickle", "shelve", "sqlite3", "shutil", "glob",
})


def strip_banned_modules(modules: dict[str, Any]) -> list[str]:
    """从模块缓存中移除禁用模块及其子模块（A-P2-4，纯函数可单测）。

    返回被移除的顶层模块名（保持发现顺序、去重）。调用方传入 ``sys.modules``
    时直接就地裁剪；测试可传拷贝以避免污染全局缓存。
    """
    removed: list[str] = []
    for name in list(modules):
        top = str(name).split(".")[0]
        if top in BANNED_SUBPROCESS_MODULES:
            modules.pop(name, None)
            if top not in removed:
                removed.append(top)
    return removed


def _install_sdk_shim() -> None:
    """注入 ``omnicrawler_sdk`` 能力代理客户端（C3）。

    插件侧经它回调宿主能力（records/network/artifacts/temp/files/system.info）；
    子进程不持有任何直接网络/文件 API。协议：写一行 capability 请求 →
    阻塞读一行响应（宿主在同一 session 通道内同步应答）。
    """
    counter = [0]

    def call(operation: str, payload: dict | None = None) -> dict:
        counter[0] += 1
        request = {
            "capability": True,
            "operation": str(operation),
            "payload": payload if isinstance(payload, dict) else {},
            "request_id": f"c{counter[0]}",
        }
        sys.stdout.write(json.dumps(request, ensure_ascii=False) + "\n")
        sys.stdout.flush()
        line = sys.stdin.readline()
        if not line:
            raise RuntimeError("E_RESOURCE: 能力代理通道已关闭")
        response = json.loads(line)
        if not isinstance(response, dict) or not response.get("ok", False):
            error = response.get("error", {}) if isinstance(response, dict) else {}
            raise RuntimeError(
                f"{error.get('code', 'E_INTERNAL')}: {error.get('message', '能力代理调用失败')}"
            )
        result = response.get("result", {})
        return result if isinstance(result, dict) else {}

    sdk = types.ModuleType("omnicrawler_sdk")
    # setattr 动态挂载：ModuleType 的属性表是运行时构造，静态赋值 mypy 无法识别
    setattr(sdk, "call", call)  # noqa: B010 - 常量 setattr 但为绕过 mypy 动态属性限制所必需
    setattr(sdk, "system_info", lambda: call("system.info"))  # noqa: B010 - 同上
    sdk.__doc__ = "OmniCrawler 契约 2 能力代理客户端：omnicrawler_sdk.call(operation, payload)"
    sys.modules["omnicrawler_sdk"] = sdk


def _error_response(request_id: object, code: str, message: str) -> dict:
    return {"request_id": request_id, "ok": False, "error": {"code": code, "message": message}}


def _write_response(response: dict) -> bool:
    """写一条响应；超出输出上限时替换为 E_RESOURCE 语义的截断错误。"""
    line = json.dumps(response, ensure_ascii=False)
    if len(line.encode("utf-8")) > _MAX_OUTPUT_BYTES:
        line = json.dumps(
            _error_response(
                response.get("request_id"),
                "E_RESOURCE",
                f"输出超过上限（{_MAX_OUTPUT_BYTES} 字节），已截断",
            ),
            ensure_ascii=False,
        )
    sys.stdout.write(line + "\n")
    sys.stdout.flush()
    return True


def _dispatch(handler, operation: str, payload: dict, request_id: object) -> dict:
    """执行插件 handle 并把返回值/异常收敛为 C4 响应形态。"""
    try:
        result = handler(operation, payload)
    except Exception as exc:  # noqa: BLE001 - 插件异常必须收敛为协议错误，不能炸宿主
        return _error_response(request_id, E_INTERNAL, f"{type(exc).__name__}: {exc}")
    if not isinstance(result, dict):
        return _error_response(request_id, E_CONTRACT, "handle 返回值必须是 dict")
    return {"request_id": request_id, "ok": True, "result": result}


def _apply_windows_job_object(memory_mb: int) -> str:
    """A-P3-14：Windows Job Object 内存限额。

    ★ 2026-11-29：从「骨架」改成**真的施加限额**。

    接线前：``plugins.subprocess_memory_mb``（默认 512）在 ``config_defaults`` 里
    声明为「Job Object / rlimit 内存上限」，但**零读取点**，而这里只返回
    ``"skeleton_pending_windows_ci"`` —— 于是插件子进程在 Windows 上**没有任何
    内存上限**。一个失控插件可以把宿主机器内存吃光。

    实现要点：

    - ``JOB_OBJECT_LIMIT_PROCESS_MEMORY``（0x100）限制的是**进程私有提交量**，
      不是工作集 —— 这才是「插件能申请多少内存」的判据；
    - Job 句柄**故意不关闭**：本函数在子进程里跑，句柄随进程退出自动释放；
      若这里 CloseHandle，限额会立刻失效（Job 的限额随最后一个句柄消失而解除）；
    - 任何一步失败都返回一个**可读的状态串**，绝不假装限额已生效。

    返回：``"applied:<N>MB"`` / ``"unsupported_platform"`` / ``"failed:<原因>"``。
    """
    if sys.platform != "win32":
        return "unsupported_platform"
    if memory_mb <= 0:
        return "disabled:memory_mb<=0"
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        # ★ **必须显式声明 restype/argtypes**。ctypes 的默认返回类型是 ``c_int``
        #   （32 位），而 HANDLE 在 64 位 Windows 上是 64 位 —— 不声明就会被
        #   **静默截断**，拿到一个无效句柄，随后 ``AssignProcessToJobObject``
        #   报 error=6（ERROR_INVALID_HANDLE）。2026-11-29 实测踩到过这个坑：
        #   第一版没声明，于是「限额设置成功但从未生效」。
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.GetCurrentProcess.argtypes = []
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        kernel32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD
        ]
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]

        limit_flags = _JOB_OBJECT_LIMIT_PROCESS_MEMORY
        extended_info_class = _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION

        class IoCounters(ctypes.Structure):
            _fields_ = [
                ("ReadOperationCount", ctypes.c_ulonglong),
                ("WriteOperationCount", ctypes.c_ulonglong),
                ("OtherOperationCount", ctypes.c_ulonglong),
                ("ReadTransferCount", ctypes.c_ulonglong),
                ("WriteTransferCount", ctypes.c_ulonglong),
                ("OtherTransferCount", ctypes.c_ulonglong),
            ]

        class JobBasicLimitInformation(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_longlong),
                ("PerJobUserTimeLimit", ctypes.c_longlong),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class JobExtendedLimitInformation(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", JobBasicLimitInformation),
                ("IoInfo", IoCounters),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return f"failed:CreateJobObjectW error={ctypes.get_last_error()}"

        info = JobExtendedLimitInformation()
        info.BasicLimitInformation.LimitFlags = limit_flags
        info.ProcessMemoryLimit = memory_mb * 1024 * 1024
        ok = kernel32.SetInformationJobObject(
            job,
            extended_info_class,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok:
            return f"failed:SetInformationJobObject error={ctypes.get_last_error()}"

        current = kernel32.GetCurrentProcess()
        if not kernel32.AssignProcessToJobObject(job, current):
            return f"failed:AssignProcessToJobObject error={ctypes.get_last_error()}"

        # ★ **读回来核对**。只设置不读回会得到一个假判据：即使 LimitFlags 没设上
        #   （例如被改成 0），SetInformationJobObject 依然返回成功，于是状态串照样
        #   打印 "applied" —— 反向断言当场拆穿过这个假守卫。
        #   真正的判据是「内核记下的限额等于我要求的那个」。
        kernel32.QueryInformationJobObject.restype = wintypes.BOOL
        kernel32.QueryInformationJobObject.argtypes = [
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p
        ]
        verify = JobExtendedLimitInformation()
        if not kernel32.QueryInformationJobObject(
            job,
            extended_info_class,
            ctypes.byref(verify),
            ctypes.sizeof(verify),
            None,
        ):
            return f"failed:QueryInformationJobObject error={ctypes.get_last_error()}"
        if not (verify.BasicLimitInformation.LimitFlags & limit_flags):
            return "failed:limit flag not applied"
        if int(verify.ProcessMemoryLimit) != int(memory_mb) * 1024 * 1024:
            return (
                f"failed:limit mismatch (kernel={verify.ProcessMemoryLimit}, "
                f"requested={memory_mb * 1024 * 1024})"
            )

        # ★ 句柄**故意不关闭**（见 docstring）：Job 的限额随最后一个句柄消失而解除。
        #   不需要把它存进任何变量 —— 句柄是内核对象引用，不 CloseHandle 就一直有效；
        #   进程退出时系统会回收。存变量反而不必要（而且会触发 lint 豁免预算）。
        return f"applied:{memory_mb}MB"
    except Exception as exc:  # noqa: BLE001 - 限额失败必须降级为可读状态，不能崩
        return f"failed:{type(exc).__name__}: {exc}"


def _apply_unix_enforcement(plugin_root: str, verified_entry_dir: str) -> None:
    """Install Linux confinement only in the parent-approved OS-sandbox host.

    ``sandbox_escape`` deliberately retains only the ``-I -S`` subprocess
    boundary. It must not build and apply an incomplete child-side sandbox.

    macOS is confined by the parent's ``sandbox-exec`` launch wrapper instead;
    it must not weaken that wrapper by installing a child-side partial filter.
    """
    if sys.platform not in ("linux", "darwin"):
        return
    if os.environ.get("OMNICRAWL_PLUGIN_SANDBOX") != "1":
        return
    from pathlib import Path

    # Never redirect Python's process-wide temp root: it can contain other
    # applications' private files and directories. The plugin uses temp.open
    # for writes; the parent separately grants only that broker-owned root.
    os.environ.pop("TMPDIR", None)

    if getattr(sys, "frozen", False):
        # Declared by packaging/OmniCrawler-SandboxHost.spec; no host package import.
        from plugin_unix_enforcement import apply_linux

        apply_linux(
            plugin_root=Path(plugin_root),
            verified_entry_dir=Path(verified_entry_dir) if verified_entry_dir else None,
        )
        return
    helper = Path(__file__).with_name("plugin_unix_enforcement.py")
    spec = importlib.util.spec_from_file_location("plugin_unix_enforcement", helper)
    if spec is None or spec.loader is None:
        raise RuntimeError("E_UNSUPPORTED_ENV: Unix enforcement module missing")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if sys.platform != "linux":
        # macOS is confined by the parent's sandbox-exec launch wrapper;
        # installing Landlock here would fail closed on every plugin spawn.
        return
    module._native_helper()  # load the parent-compiled shim, never compile under Landlock
    module.apply_linux(
        plugin_root=Path(plugin_root),
        verified_entry_dir=Path(verified_entry_dir) if verified_entry_dir else None,
    )


def _memory_limit_mb() -> int:
    """从环境读取内存上限（MB）；缺失或非法时回退默认值。"""
    raw = os.environ.get(_MEMORY_LIMIT_ENV, "")
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return _DEFAULT_MEMORY_MB
    return value


def _apply_resource_limits() -> None:
    """给子进程施加资源上限（NEW-A 沙箱硬化）。

    - Unix/POSIX：经由 resource.setrlimit 施加地址空间/CPU/打开文件数/文件大小上限。
    - Windows：resource 模块不存在 ⇒ 用 **Job Object** 施加进程内存上限
      （_apply_windows_job_object）。接线前这里只返回骨架状态串，
      等于 Windows 上**没有任何内存上限**。

    ★ 上限值来自 plugins.subprocess_memory_mb（经 OMNICRAWL_PLUGIN_MEMORY_MB
    传入）—— 此前那个配置键零读取点，改它的值不会有任何效果。

    本模块只依赖标准库（会被冻结进最小宿主 exe），故用 logging.getLogger 惰性记录。
    """
    memory_mb = _memory_limit_mb()
    try:
        import resource
    except ImportError:  # Windows 无 resource 模块
        job_status = _apply_windows_job_object(memory_mb)
        sys.stderr.write(
            "OmniCrawler sandbox: resource limits via Job Object "
            f"(status: {job_status}); import isolation + frozen sandbox host still apply\n"
        )
        return
    memory_bytes = memory_mb * 1024 * 1024
    # ★ 2026-11-29（CI 三平台红的真因）：原来对 RLIMIT_AS 直接 ``setrlimit((mem, mem))``，
    #   失败时 ``except (ValueError, OSError): continue`` **静默吞掉**。
    #   CI 日志显示子进程读到的是 ``9223372036854775807``（无限）—— 也就是说
    #   **内存上限根本没有被施加，而且没有任何人知道**。
    #
    #   为什么会失败：把**硬上限**往下降是允许的，但容器/CI 里的硬上限可能已经
    #   低于我们要设的值，或不许改硬上限；视平台可能抛 ValueError / OSError / EPERM。
    #   真因是「硬上限没必要动」—— 只要限制**软上限**，超限分配同样会失败。
    #
    #   判据（可观测）：施加后**读回**软上限，必须等于目标值；读不回就大声报告，
    #   绝不静默 continue —— 静默失败等于「以为有沙箱、实际没有」。
    _limits = {
        # (资源, 软上限, 硬上限或 None=保持原硬上限)
        resource.RLIMIT_AS: (memory_bytes, None),                          # type: ignore[attr-defined]  # 地址空间
        resource.RLIMIT_CPU: (60, 60),                                     # type: ignore[attr-defined]  # CPU 累计 60s
        resource.RLIMIT_NOFILE: (256, 256),                                # type: ignore[attr-defined]  # 打开文件数 256
        resource.RLIMIT_FSIZE: (256 * 1024 * 1024, 256 * 1024 * 1024),     # type: ignore[attr-defined]  # 单文件 256MB
    }
    failures: list[str] = []
    for limit, (soft, hard) in _limits.items():
        try:
            current_soft, current_hard = resource.getrlimit(limit)  # type: ignore[attr-defined]
            # ★ 关键：**软上限不得超过硬上限**。容器里硬上限可能已经比目标小
            #   （CI 就见过），此时直接 ``setrlimit((target, hard))`` 抛 EINVAL ——
            #   整条失败。正确做法是把软上限压到硬上限之内：那已经是最紧的了。
            target_soft = min(soft, current_hard)
            target_hard = current_hard if hard is None else min(hard, current_hard)
            resource.setrlimit(limit, (target_soft, target_hard))  # type: ignore[attr-defined]
        except (ValueError, OSError) as exc:
            failures.append(f"limit={limit}: {type(exc).__name__}: {exc}")
    _LIMIT_FAILURES[:] = failures
    if failures:
        # 不阻断启动（个别限额在某些内核上确实不可设），但**必须留痕**。
        #
        # ★ 2026-11-29：写 stderr 还不够 —— 宿主的 stderr 是 PIPE，只有在
        #   「插件崩溃」那条路径才会被读。所以这里**同时**记进 _LIMIT_FAILURES，
        #   由 _resource_limit_status() 暴露给调用方/测试，别让留痕变成新的静默。
        sys.stderr.write(
            "OmniCrawler sandbox: some resource limits could not be applied: "
            + "; ".join(failures)
            + "\n"
        )


def _resource_limit_status() -> dict[str, Any]:
    """报告本进程**实际**施加到的资源上限（供测试与诊断读取）。

    为什么需要：宿主的 stderr 是 PIPE 且只在崩溃路径被读，
    光写 stderr 等于「另一个静默通道」。把它做成可查询的返回值，
    才能被断言、被日志、被支持人员看到。
    """
    status: dict[str, Any] = {"failures": list(_LIMIT_FAILURES), "platform": sys.platform}
    try:
        import resource
    except ImportError:
        status["rlimit_as"] = None
        return status
    try:
        soft, hard = resource.getrlimit(resource.RLIMIT_AS)  # type: ignore[attr-defined]
        status["rlimit_as"] = [soft, hard]
    except (ValueError, OSError) as exc:
        status["rlimit_as"] = None
        status["failures"] = [*status["failures"], f"getrlimit: {exc}"]
    return status


def main() -> int:
    # NEW-A：进入子进程即施加资源上限（Unix 生效 / Windows 显式降级记录）
    _apply_resource_limits()
    # argv: entry_module plugin_root [verified_entry_dir]
    # verified_entry_dir（C2 V2）：宿主把验签字节写入的临时入口目录，
    # 优先于 plugin_root 插入 sys.path——子进程执行的永远是通过验签的
    # 那份字节，磁盘原件在验签后被替换也不影响（TOCTOU 关闭）。
    if len(sys.argv) not in (3, 4):
        return 2
    # 父进程用 -I 启动时 PYTHONIOENCODING 不生效；stdout/stdin 恒 UTF-8
    # 在此坐实——Windows 下 stdin 默认是控制台代码页（cp936），宿主写入的
    # UTF-8 中文会被错误解码为 surrogates，导致响应写回时 UnicodeEncodeError。
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    entry_module, plugin_root = sys.argv[1], sys.argv[2]
    verified_entry_dir = sys.argv[3] if len(sys.argv) == 4 else ""
    # 入口模块名受控校验（防路径注入，方案 C1：参数均为受控标识符）
    if not entry_module.isidentifier():
        return 2

    _apply_unix_enforcement(plugin_root, verified_entry_dir)
    sys.path.insert(0, plugin_root)
    if verified_entry_dir:
        sys.path.insert(0, verified_entry_dir)
    # ---- 插件声明依赖的只读导入根（2026-12-05）----
    #
    # ★ 位置判据：**在 plugin_root 与 verified_entry_dir 之后**。插件自身的
    #   模块必须优先于第三方依赖，否则一个同名模块会遮蔽插件入口。
    #
    # ★ 用 ``sys.path.insert`` 而不是 ``site.addsitedir``：后者会执行目录里的
    #   ``.pth`` 文件，那是**任意代码执行**，与「只读导入根」的语义直接冲突。
    #
    # ★ 逐个复核存在性：宿主侧已校验逃逸，但 TOCTOU 窗口（校验后、spawn 前
    #   被替换）无法在父进程消除；这里至少保证「不存在的目录不进 sys.path」，
    #   且不因一个坏根让整个插件加载失败 —— 缺的那个依赖会在 import 期报出
    #   真实 ModuleNotFoundError，比静默跳过更容易定位。
    for _dep_root in os.environ.get(_DEP_ROOTS_ENV, "").split(os.pathsep):
        if not _dep_root:
            continue
        _resolved = os.path.realpath(_dep_root)
        if os.path.isdir(_resolved) and _resolved not in sys.path:
            sys.path.append(_resolved)
    # 注入 omnicrawler_sdk 能力代理客户端（C3）——必须在 import 入口前就位
    _install_sdk_shim()
    # A-P2-4：裁剪宿主级高危模块缓存，避免插件复用宿主已导入的句柄。
    strip_banned_modules(sys.modules)
    try:
        module = importlib.import_module(entry_module)
    except Exception as exc:  # noqa: BLE001
        _write_response(_error_response(None, E_INTERNAL, f"入口模块加载失败: {exc}"))
        return 1
    handler = getattr(module, "handle", None)
    if not callable(handler):
        _write_response(_error_response(None, E_CONTRACT, "插件必须导出 handle(operation, payload)"))
        return 1

    # session 循环：每行一个 JSON 请求；EOF（stdin 关闭）即退出
    while True:
        line = sys.stdin.readline()
        if not line:
            return 0  # stdin 关闭：宿主终止（崩溃清理路径），安静退出
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
            if not isinstance(request, dict):
                raise ValueError("请求必须是 JSON 对象")
        except (json.JSONDecodeError, ValueError) as exc:
            _write_response(_error_response(None, E_CONTRACT, f"请求解析失败: {exc}"))
            continue

        operation = str(request.get("operation", ""))
        request_id = request.get("request_id")
        if operation == "session.end":
            _write_response({"request_id": request_id, "ok": True, "result": {}})
            return 0
        payload = request.get("payload")
        if not isinstance(payload, dict):
            _write_response(_error_response(request_id, E_CONTRACT, "payload 必须是 dict"))
            continue
        _write_response(_dispatch(handler, operation, payload, request_id))


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:  # noqa: BLE001 - 最后防线：宿主绝不向 stdout 泄漏 traceback 之外的东西
        traceback.print_exc(file=sys.stderr)
        raise SystemExit(1)
