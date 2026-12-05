"""Manifest validation and fail-closed subprocess boundary for local plugins.

Phase 2a（C1/C1a/C4）：
- 启动命令经 ``plugin_backend.resolve_backend_command()`` 解析——冻结产物用
  最小宿主 exe（omnicrawler-sandbox-host，不含 omnicrawler），源码模式用
  ``python -I -S``。
- ``PluginSubprocessSession``：每 run 每插件一次 spawn，会话内多次
  handle 调用复用同一进程（顺序调用，单请求-单响应协议不变）。
- ``IsolatedPluginRunner.call`` 保留为一次性兼容封装（spawn→call→end）。

协议（JSON-RPC over stdin/stdout v1）：请求/响应各一行 JSON；错误码权威
清单见 plugin_subprocess.py（E_CONTRACT/E_PERMISSION/E_QUOTA/E_RESOURCE/
E_INTERNAL/E_EGRESS_BLOCKED/E_UNSUPPORTED_ENV）。
"""

from __future__ import annotations

import itertools
import json
import logging
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import plugin_backend
from .plugin_broker_contracts import E_INTERNAL, E_RESOURCE
from .plugin_os_sandbox import E_UNSUPPORTED_ENV, resolve_sandbox_mode

LOGGER = logging.getLogger(__name__)


def _redact_child_output(text: str) -> str:
    """子进程输出在进入异常/审计文本前脱敏（D4.2）。

    ★ 实现放在 :func:`plugin_defense.redact_subprocess_output` —— 那是 D4.2 的
    单一真源，本函数只是它的调用点。**不要**在这里再写一遍规则：两份脱敏规则
    漂移过一次（``security.redaction`` 声称做高熵 token 检测但没做）。

    ★ 为什么是**函数内导入**：``quality.diagnostics`` 实测约 81 ms，而本模块位于
    GUI 启动链的插件加载入口上。只有「插件进程意外退出」这一条异常路径会走到这里，
    为它让每次启动都付 81 ms 不划算。

    ★ 为什么必须有这一步：``stderr_tail`` 的原文会进 ``RuntimeError`` 文本，
    该文本经 ``pipeline/_run.py`` 写进 run summary、并经
    ``state_store.add_error()`` 落进 SQLite ``errors.message`` —— 那是 GUI
    错误对话框与诊断报告的数据源，**不是** 经 ``LOGGER`` 的那条（那条另有
    ``redact_url`` 兜着）。插件可以往 stderr 打任意内容，包括它自己收到的凭据。
    """
    from .plugin_defense import redact_subprocess_output

    return redact_subprocess_output(text)


ALLOWED_PERMISSIONS = {
    "records:read", "records:write", "artifacts:read", "artifacts:write",
    "responses:read", "responses:payload", "network:scoped", "temp:write",
    "state:read", "state:write",
    # 用户在宿主界面明确选择的目录，仅通过不透明句柄做有界访问；
    # background surface 始终由宿主渲染，插件不能注入 QWidget/网页脚本。
    "resources:read", "surfaces:background",
    # ★ 2026-11-28：前景层（浮层）。刻意与 `surfaces:background` **分开** ——
    #   前景比背景更接近「遮住我的界面」，用户应能只给其一。
    "surfaces:foreground",
    "render:local", "render:scripted",
    # Phase 2a：files:read（manifest input_files 白名单，Phase 2b 正式化）；
    # secrets:read（O 例外路径，方案 O2-B；默认走代理密钥零暴露）
    "files:read", "secrets:read",
    # 2026-11-17：组件式 OCR 代理（文档工作台插件化）。
    # 授予的是「**请宿主代为调用已验签组件**」的权利，**不是**读信任根、
    # 拿注册表锁、或直接启动组件的权利 —— 那三项始终留在宿主。
    "component:ocr",
    # ★ 2026-11-27：运行期切换主题。
    # 刻意**不**把它并进 `ui:*` 那一族 —— 那一族对本地插件是自动批准的
    # （加载期声明 UI 注册面），而运行期改整个界面配色必须**显式**授权。
    "theme:apply",
}


@dataclass(frozen=True, slots=True)
class PluginPackageManifest:
    plugin_id: str
    version: str
    publisher: str
    compatible_core: str
    permissions: tuple[str, ...]
    signature: str

    def validate(self, approved_permissions: set[str]) -> None:
        if not self.plugin_id or not self.version or not self.publisher or not self.signature:
            raise ValueError("插件必须包含ID、版本、发布者和签名")
        unknown = set(self.permissions) - ALLOWED_PERMISSIONS
        if unknown:
            raise ValueError(f"插件声明未知权限: {sorted(unknown)}")
        missing = set(self.permissions) - approved_permissions
        if missing:
            raise PermissionError(f"插件权限尚未批准: {sorted(missing)}")


def _subprocess_env() -> dict[str, str]:
    """子进程 env 白名单（B01-016：PYTHON* 均不传）。

    Windows 解释器初始化依赖 SystemRoot/TEMP——全量替换会丢，历史引发
    _Py_HashRandomization_Init 偶发失败，故继承保留这四个键。
    """
    env = {}
    for key in ("SystemRoot", "SYSTEMROOT", "TEMP", "TMP"):
        if key in os.environ:
            env[key] = os.environ[key]
    return env


class PluginSubprocessSession:
    """会话模式运行器：一次 spawn、多次顺序调用（C1a）。

    异常路径：任一调用超时/崩溃 → 会话终止（kill），后续调用直接抛
    RuntimeError（E_RESOURCE 语义，不自动重 spawn，保持确定性）。
    """

    def __init__(
        self,
        plugin_root: Path,
        entry_module: str,
        *,
        timeout_seconds: float = 30.0,
        handshake_timeout: float | None = None,
        verified_bytes: bytes | None = None,
        sandbox_escape: bool = False,
        allow_degraded_sandbox: bool = False,
    ) -> None:
        root = plugin_root.resolve()
        if not root.is_dir():
            raise ValueError("插件路径无效")
        if not entry_module.isidentifier():
            raise ValueError("插件入口模块名必须是合法标识符")
        self.plugin_root = root
        self.entry_module = entry_module
        self.timeout_seconds = max(0.1, timeout_seconds)
        self._counter = itertools.count(1)
        self._proc: subprocess.Popen[str] | None = None
        self._handshake_timeout = handshake_timeout
        self._first_call = True
        # C2 V2：验签字节 → 会话专属临时入口目录；子进程执行的永远是通过
        # 验签的这份字节（磁盘原件验签后被替换也不影响，TOCTOU 关闭）。
        self._verified_bytes = verified_bytes
        self._verified_entry_dir: Path | None = None
        # A-P1-2：spawn 前置沙箱裁决参数；escape 仅关闭 OS 层、保留子进程边界。
        self._sandbox_escape = sandbox_escape
        self._allow_degraded_sandbox = allow_degraded_sandbox
        #: 子进程内存上限（MB）。由适配器从 ``plugins.subprocess_memory_mb`` 传入；
        #: None ⇒ 不设（保持子进程内默认值 512）。
        self._memory_limit_mb: int | None = None
        #: ★ 2026-12-05：插件声明依赖的**只读导入根**（由 ``plugin_dep_roots``
        #: 解析并校验逃逸后交来，适配器经 ``_SubprocessSessionHost`` 注入）。
        #:
        #: 为什么是独立通道而不是并进 ``_RUNTIME_READ_ROOTS_ENV``：后者只在
        #: ``mode == "os"`` 且 linux/darwin 时设置，且同时是 Landlock 的读授权
        #: 来源；而依赖根必须在**所有平台**上都能让子进程 import —— Windows
        #: 没有 Landlock，但 ``-I -S`` 导入隔离仍在，插件仍需要这条路径。
        #:
        #: 只读不变式：写入根只有 ``_RUNTIME_ROOTS_ENV``，本属性永不出现在那里。
        self._dependency_roots: tuple[Path, ...] = ()
        self.sandbox_mode = ""
        self.sandbox_reason = ""
        self._owned_temp_root: Path | None = None
        #: 会话是否已因崩溃/通信失败被判死。
        #:
        #: ★ 2026-11-29：``_request`` 在 ``_proc is None`` 时**会自动 start()**。
        #: 这与 ``plugins.session_restart_on_error=False``（默认：崩溃后不重启，
        #: 保持确定性）**冲突** —— 崩溃被 kill 之后，下一次调用会静默重 spawn，
        #: 于是「崩溃」变成「透明重试」，错误不再可复现。
        #: 置位后 ``_request`` 直接报「会话已终止」，让调用方决定要不要换新会话。
        self._dead = False

    # ---- 生命周期 ----

    def start(self) -> None:
        # 显式 start() 是「开一个新会话」的意图 ⇒ 清掉上一次的死亡标记。
        # （`_request` 里的自动 start 只在 `_dead` 为假时才走得到。）
        self._dead = False
        # A-P1-2：spawn 前置 OS 沙箱裁决——不可用 fail-closed 拒载，降级档须显式开关，
        # 逃生开关仅关闭 OS 层并在日志横幅显式告警。实际 Landlock/Seatbelt 按平台启动路径安装。
        #
        # ★ 2026-12-05：Windows **不再**可能拿到 mode == "os" —— AppContainer 只探测导出、
        # 未接线，受限令牌/Low IL 零实现，故一律 degraded（须 plugins.allow_degraded_sandbox）
        # 或 refuse。degraded 在 Windows 上的实际边界 = 子进程 + `-I -S` 导入隔离
        # + Job Object 内存上限（后者经 OMNICRAWL_PLUGIN_MEMORY_MB，与 mode 无关）。
        # ---- D4.5：宿主磁盘余量（方案 Phase 2a）----
        #
        # 沙箱子进程会写 temp / 工件；磁盘几乎写满时 spawn 一个会话，结果是
        # 插件在半途失败、错误信息离根因很远。这里在 spawn **之前** fail-closed。
        #
        # ★ 此前 ``plugin_defense.check_host_disk_free`` 只有单测、零调用。
        from .plugin_defense import check_host_disk_free  # noqa: PLC0415 - 异常路径才需要

        if not check_host_disk_free(self.plugin_root):
            raise RuntimeError(
                f"{E_RESOURCE}: 宿主磁盘剩余空间不足（插件 {self.entry_module} 无法启动会话）"
            )

        mode, reason = resolve_sandbox_mode(
            sandbox_escape=self._sandbox_escape,
            allow_restricted_token_fallback=self._allow_degraded_sandbox,
        )
        self.sandbox_mode = mode
        self.sandbox_reason = reason
        if mode == "refuse":
            raise RuntimeError(f"{E_UNSUPPORTED_ENV}: {reason}")
        if mode == "degraded":
            # ★ 降级档是 WARNING 而不是 info：它意味着**没有 OS 级隔离**，
            # 而这是用户显式开关换来的（如实告警，不是失败）。
            LOGGER.warning("插件沙箱显式降级档（未达 OS 级隔离）: %s", reason)
        elif mode == "none":
            LOGGER.warning("插件沙箱逃生开关开启，仅保留子进程边界: %s", reason)
        else:
            LOGGER.info("插件 OS 沙箱裁决: %s", reason)

        import tempfile

        command, default_handshake = plugin_backend.resolve_backend_command()
        command = [*command, self.entry_module, str(self.plugin_root)]
        if self._verified_bytes is not None:
            self._verified_entry_dir = Path(
                tempfile.mkdtemp(prefix="omnicrawler-verified-entry-")
            )
            (self._verified_entry_dir / f"{self.entry_module}.py").write_bytes(
                self._verified_bytes
            )
            command.append(str(self._verified_entry_dir))
        child_env = _subprocess_env()
        # ---- D4.3：配置零透传（方案 Phase 2a）----
        #
        # ``_subprocess_env`` 是**白名单**（只留 SystemRoot/TEMP 四个），所以
        # 这里本该恒为空。断言的价值在于：将来有人给白名单加一条 ``OMNICRAWL_*``
        # （例如为了传 runtime roots）时，**立刻**在这里炸，而不是等审计发现
        # 「插件进程能读到宿主的凭据**配置**」。
        #
        # ★ 此前 ``plugin_defense.assert_no_config_leak`` 只有单测、零调用。
        from .plugin_defense import assert_no_config_leak  # noqa: PLC0415

        leaked = assert_no_config_leak(child_env)
        if leaked:
            raise RuntimeError(
                f"{E_INTERNAL}: 子进程环境泄漏宿主配置键 {sorted(leaked)}"
            )
        # ---- 子进程内存上限（plugins.subprocess_memory_mb）----
        #
        # ★ 2026-11-29：这个配置键此前**零读取点**，而 Windows 侧的
        #   ``_apply_windows_job_object`` 只是个返回骨架状态串的空函数 ——
        #   因此插件子进程在 Windows 上**没有任何内存上限**，一个失控插件
        #   可以把宿主机器吃光。这里把配置值传进子进程，由它施加。
        if self._memory_limit_mb is not None:
            from .plugin_subprocess import _MEMORY_LIMIT_ENV

            child_env[_MEMORY_LIMIT_ENV] = str(int(self._memory_limit_mb))
        # ---- 插件声明依赖的只读导入根（2026-12-05）----
        #
        # ★ 与 mode 无关：degraded / none 档同样要传。判据是「子进程能不能
        #   import 到它声明的依赖」，而不是「有没有 OS 沙箱」—— 没有 Landlock
        #   的平台上，``-I -S`` 导入隔离 + 入口 AST 白名单仍在，但插件仍需要
        #   这条 sys.path 才能 import 成功。
        #
        # ★ 只读：这里**永不**写 ``_RUNTIME_ROOTS_ENV``（那是可写根）。
        #
        # ★ 逃逸校验已在 ``plugin_dep_roots`` 完成（``Path.resolve()`` +
        #   ``is_relative_to``）；这里只做「已解析 + 是目录」的兜底复核，
        #   不重复实现判据 —— 两份逃逸判据会漂移。
        if self._dependency_roots:
            from .plugin_subprocess import _DEP_ROOTS_ENV

            roots = [
                str(Path(root).resolve())
                for root in self._dependency_roots
                if Path(root).is_dir()
            ]
            if roots:
                # ★ ``os`` 在本函数后面的 linux/darwin 分支里被 ``import os``
                #   重新绑定成局部名（ruff F823）。这里刻意用 ``os.pathsep``
                #   而不是引入新名字：``os`` 模块在函数顶部已导入，分隔符常量
                #   与平台无关，用 ``Path.os.pathsep`` 反而更绕。
                #   为消除 F823，把下面那个 ``import os`` 删掉（顶部已有）。
                child_env[_DEP_ROOTS_ENV] = os.pathsep.join(roots)

        kwargs: dict[str, Any] = dict(
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            cwd=self.plugin_root,
            env=child_env,
        )
        if mode == "os":
            # ★ 哨兵语义 = 「子进程运行在 OS 沙箱内」（plugin_defense.ALLOWED_CHILD_ENV_KEYS）。
            #   **degraded / none 一律不设**：在 Windows 降级档上设它等于新造一处
            #   「声称在 OS 沙箱内」的虚报，而它唯一的读者 _apply_unix_enforcement
            #   对非 linux/darwin 直接 return —— 写了也没有任何效果。
            kwargs["env"]["OMNICRAWL_PLUGIN_SANDBOX"] = "1"
        if sys.platform == "win32":
            # CREATE_NO_WINDOW（0x08000000，env_checker.py:62 模式）
            kwargs["creationflags"] = 0x08000000
        if mode == "os" and sys.platform in ("linux", "darwin"):
            # ★ 2026-12-05：删掉这里的 ``import os`` —— 模块顶部已导入，而本函数
            #   里新增的依赖根写入（``os.pathsep.join``）在它**之前**执行，
            #   局部 ``import os`` 会让 ruff 判 F823（局部变量先引用后赋值）。
            from . import plugin_broker
            from .plugin_unix_enforcement import (
                _RUNTIME_READ_ROOTS_ENV,
                _RUNTIME_ROOTS_ENV,
                _standard_library_roots,
            )

            temp_root = Path(tempfile.mkdtemp(prefix="omnicrawler-plugin-scope-"))
            self._owned_temp_root = temp_root
            plugin_broker.CapabilityBroker(permissions=set(), system_info={}, temp_root=temp_root)
            kwargs["env"][_RUNTIME_ROOTS_ENV] = str(temp_root)
            kwargs["env"][_RUNTIME_READ_ROOTS_ENV] = os.pathsep.join(
                str(root) for root in _standard_library_roots()
            )
            if sys.platform == "linux":
                from .plugin_unix_enforcement import _native_helper
                helper = _native_helper()  # compile in parent before child confinement
                kwargs["env"]["OMNICRAWL_LANDLOCK_HELPER"] = helper.__file__
            # Keep the helper valid while the child host imports it. It is a
            # module containing irreversible confinement, not plugin payload.
        try:
            if mode == "os" and sys.platform == "darwin":
                from .plugin_unix_enforcement import darwin_launch
                command = darwin_launch(
                    command,
                    plugin_root=self.plugin_root,
                    verified_entry_dir=self._verified_entry_dir,
                )
            self._proc = subprocess.Popen(command, **kwargs)
        except FileNotFoundError as exc:
            raise RuntimeError(f"沙箱后端不可用: {exc}") from exc
        except OSError as exc:
            self._cleanup_verified_entry()
            raise RuntimeError(f"插件 OS 沙箱创建失败: {exc}") from exc
        self._handshake_timeout = self._handshake_timeout or default_handshake

    def end(self) -> None:
        """发送 session.end 并回收进程与临时入口；已终止时静默。"""
        if self._proc is None:
            self._cleanup_verified_entry()
            return
        if self._proc.poll() is not None:
            self._kill()
            return
        try:
            self._request("session.end", {}, expect_response=True)
        except (RuntimeError, ValueError, OSError):
            pass
        self._kill()
        self._cleanup_verified_entry()

    def _kill(self) -> None:
        proc, self._proc = self._proc, None
        if proc is not None:
            # 先关闭子进程端再关闭父进程读端；先 close 父进程读端在
            # Windows 会等另一个线程退出 readline，从而死锁。
            if proc.poll() is None:
                proc.kill()
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        self._cleanup_verified_entry()
        self._cleanup_owned_temp_root()

    def _cleanup_owned_temp_root(self) -> None:
        if self._owned_temp_root is None:
            return
        import shutil

        shutil.rmtree(self._owned_temp_root, ignore_errors=True)
        self._owned_temp_root = None

    def _cleanup_verified_entry(self) -> None:
        """会话结束即删验签临时入口（C2 V2：防残留被本地攻击者替换利用）。"""
        if self._verified_entry_dir is not None:
            import shutil

            shutil.rmtree(self._verified_entry_dir, ignore_errors=True)
            self._cleanup_owned_temp_root()
            self._verified_entry_dir = None

    def __enter__(self) -> PluginSubprocessSession:
        self.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.end()

    # ---- 调用 ----

    def call(self, operation: str, payload: dict[str, Any]) -> dict[str, Any]:
        """会话内顺序调用；返回响应 result（ok=false 抛 RuntimeError 带错误码）。"""
        return self._request(operation, payload)

    def _request(self, operation: str, payload: dict[str, Any], expect_response: bool = True) -> dict[str, Any]:
        if self._dead:
            # 崩溃后**不静默重 spawn**：那会把「崩溃」变成「透明重试」，
            # 错误不再可复现。换新会话是调用方（适配器）的决定。
            raise RuntimeError("E_RESOURCE: 插件会话已终止（崩溃后不再自动重启）")
        if self._proc is None:
            self.start()
        proc = self._proc
        assert proc is not None and proc.stdin is not None and proc.stdout is not None
        if proc.poll() is not None:
            raise RuntimeError("E_RESOURCE: 插件会话已终止")
        request_id = f"r{next(self._counter)}"
        request = {"v": 1, "operation": operation, "payload": payload, "request_id": request_id}
        # 首次调用放宽握手时限（冻结冷启动 onefile 自解压 60s，源码模式 30s）；
        # 后续调用恢复普通超时。
        effective_timeout = self.timeout_seconds
        if self._first_call and self._handshake_timeout:
            effective_timeout = self._handshake_timeout
            self._first_call = False
        try:
            proc.stdin.write(json.dumps(request, ensure_ascii=False) + "\n")
            proc.stdin.flush()
            if not expect_response:
                return {}
            response = self._read_response(proc, effective_timeout)
        except TimeoutError:
            self._kill()
            raise
        except (OSError, ValueError) as exc:
            self._kill()
            raise RuntimeError(f"E_RESOURCE: 插件进程通信失败: {exc}") from exc
        if not response.get("ok", False):
            error = response.get("error", {})
            raise RuntimeError(f"{error.get('code', 'E_INTERNAL')}: {error.get('message', '插件执行失败')}")
        result = response.get("result", {})
        if not isinstance(result, dict):
            raise RuntimeError("E_CONTRACT: 插件返回值必须是对象")
        return result

    def _read_response(self, proc: subprocess.Popen[str], timeout: float) -> dict[str, Any]:
        """带超时读一行响应（超时杀进程，E_RESOURCE 语义）。

        用后台线程 + join(timeout)：selectors 在 Windows 不支持管道 fd，
        线程方案跨平台一致。
        """
        import threading

        holder: dict[str, Any] = {}

        def _read() -> None:
            try:
                holder["line"] = proc.stdout.readline()  # type: ignore[union-attr]
            except OSError as exc:
                holder["error"] = exc

        reader = threading.Thread(target=_read, daemon=True, name="plugin-ipc-reader")
        reader.start()
        reader.join(timeout)
        if reader.is_alive():
            self._kill()
            # 关闭读管道会解除后台线程的 readline 阻塞。Windows 文本 IO
            # 另一个线程可能刚进入 read，所以给出一个有界回收时间。
            reader.join(5)
            if reader.is_alive():
                raise RuntimeError("E_RESOURCE: 插件 IPC 读线程未在超时后退出")
            raise TimeoutError("响应超时")
        if "error" in holder:
            # ★ 2026-11-29：这里原来直接 raise holder["error"] —— 抛出的是裸
            # OSError，**不带 E_RESOURCE 前缀、也不 kill 会话**。
            # 后果（实测）：崩溃后的下一次调用拿到 [Errno 22] Invalid argument
            # 这种语焉不详的错误，而不是「会话已终止」；而且 _proc 仍非 None，
            # 适配器的 _ensure 以为会话还活着，于是不会重 spawn。
            self._kill()
            self._dead = True
            raise RuntimeError(
                f"E_RESOURCE: 插件进程通信失败: {holder['error']}"
            ) from holder["error"]
        line = holder.get("line", "")
        if not line:
            stderr_tail = ""
            if proc.stderr is not None:
                try:
                    stderr_tail = proc.stderr.read()[-500:]
                except OSError:
                    pass
            # ★ 同上：进程已经死了就必须 kill 掉会话（把 _proc 置 None），
            # 否则「意外退出」之后 _ensure 仍认为会话可用 —— 实测下一次调用
            # 会给出 [Errno 22] Invalid argument，而不是重 spawn 或明确的
            # 「会话已终止」。带 E_RESOURCE 前缀也让
            # plugins.session_restart_on_error 的重试判据能识别这一类。
            self._kill()
            self._dead = True
            raise RuntimeError(
                "E_RESOURCE: 插件进程意外退出"
                f": {_redact_child_output(stderr_tail)}" if stderr_tail else ""
            )
        value = json.loads(line)
        if not isinstance(value, dict):
            raise ValueError("响应必须是 JSON 对象")
        return value


class IsolatedPluginRunner:
    """一次性兼容封装：spawn → call → end（既有调用方不变）。"""

    def __init__(self, plugin_root: Path, *, timeout_seconds: float = 30.0) -> None:
        self.plugin_root = plugin_root.resolve()
        self.timeout_seconds = max(0.1, timeout_seconds)

    def call(self, entry_module: str, operation: str, payload: dict[str, Any]) -> dict[str, Any]:
        session = PluginSubprocessSession(self.plugin_root, entry_module, timeout_seconds=self.timeout_seconds)
        with session:
            return session.call(operation, payload)
