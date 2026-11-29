"""子进程组件适配器（Phase 2a B4 集成层）：把 pipeline 接口桥接到契约 2 会话。

契约 2 插件以 ``handle(operation, payload) -> dict`` 形态运行于子进程；pipeline
则以 source/fetcher/processor/exporter/hook 的宿主接口消费组件。本模块提供
对应适配器，把宿主侧接口翻译为经
:class:`PluginSubprocessSession` 的会话调用——pipeline 无需感知子进程边界。

序列化边界（跨进程只传 JSON）：
- CrawlRequest ↔ dict（body 经 base64）
- FetchResult ← dict（body 经 base64）

生命周期：适配器自持会话——首次调用时懒 spawn（C1a：多次 handle 复用同一
进程），close() 显式收尾。registry 以工厂形态注册（``lambda config: adapter``），
pipeline 无感知子进程边界。
"""

from __future__ import annotations

import base64
import hashlib
import threading
from dataclasses import asdict, is_dataclass, replace
from pathlib import Path
from typing import Any

from ..core.errors import PolicyBlockedError
from ..core.models import CrawlRequest, ExtractedRecord, FetchResult, ProcessResult
from .plugin_broker import CapabilityBroker, drive_loop
from .plugin_declarative import validate_view_descriptor
from .plugin_input_paths import resolve_input_entries
from .plugin_render import RenderBroker
from .plugin_resources import ResourceGrantBroker
from .plugin_sandbox import PluginSubprocessSession

CONTRACT2_HOOK_EVENTS = (
    "before_run",
    "before_fetch",
    "after_fetch",
    "after_extract",
    "before_export",
    "after_export",
    "after_run",
    "on_error",
    "before_reprocess",
    "after_reprocess",
)

#: 宿主生命周期操作前缀：这些操作可能发生在任何一次 run 之外（或跨 run），
#: 载荷因此**不带** ``run_id``；其余操作都是运行期的，一律带（见 ``_with_run_id``）。
#:
#: ★ **每一项都必须对应真实存在的能力操作**，否则它就是一段永远不会命中的空预留。
#:   门禁 `tools/gates/check_lifecycle_prefixes.py` 逐项验证这一点（空集合判红）。
#:
#: 2026-11-27 删除 ``"capability."``：全仓没有任何 ``capability.*`` 操作 ——
#: 能力版本协商**已在启动插件代码之前** fail-closed 完成
#: （``plugin_broker_contracts.validate_required_capabilities``），
#: ``system.info`` 也已返回完整 ``capability_versions``。运行期再协商没有语义空间：
#: 插件拿到版本表时自身代码还没跑。
#: 若日后要做「运行期申请能力版本提升」，那是新功能，需补真实操作并同步本表。
_HOST_LIFECYCLE_OPERATION_PREFIXES = ("view.", "resource.")


def _is_host_lifecycle_operation(operation: str) -> bool:
    return operation.startswith(_HOST_LIFECYCLE_OPERATION_PREFIXES)


#: 传给插件子进程前必须遮蔽的请求头。
#:
#: ★ 2026-11-24：本表与 `security.egress._SENSITIVE_HEADER`、
#: `fetching.browser_guards._SENSITIVE_HEADER_NAMES` 是**同一件事的三份实现**，
#: 此前漏了 `api-key` 与 `x-auth-token` —— 实测这两个头会**原样**进入生命周期
#: JSON（`_redact_headers` 是真实出口）。三份名单必须同口径。
#:
#: 改动这份时请同时核对另外两份；`tests/unit/security/test_header_lists_parity.py`
#: 会拦下不一致。
_SENSITIVE_HEADERS = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "cookie",
        "set-cookie",
        "x-api-key",
        "api-key",
        "x-auth-token",
    }
)


def _system_info(config: Any | None) -> dict[str, Any]:
    from .._version import __version__
    from . import plugin_backend

    return {
        "version": __version__,
        "backend": plugin_backend.backend_name(),
        "platform": __import__("sys").platform,
    }


def _build_broker(
    *,
    permissions: set[str],
    input_files: tuple[str, ...],
    config: Any | None,
    state_store: Any | None,
    run_id: str,
    dataset_reader: Any | None,
    network_client: Any | None,
    secrets_allowlist: tuple[str, ...] = (),
    secret_resolver: Any | None = None,
    audit_hook: Any | None = None,
    plugin_id: str = "",
    plugin_author_fingerprint: str = "local",
    plugin_state_schema: int = 1,
    trace_full: bool = False,
    daily_quota: Any | None = None,
    egress_policy: str = "prompt",
    resource_broker: ResourceGrantBroker | None = None,
    render_broker: RenderBroker | None = None,
    surface_service: Any | None = None,
    progress_relay: Any | None = None,
    foreground_service: Any | None = None,
) -> CapabilityBroker:
    workspace = getattr(config, "workspace", None)
    project_root = getattr(config, "root", None)
    project_scope = str(
        Path(project_root or getattr(state_store, "path", Path.cwd()).parent).resolve()
    )
    plugin_storage_id = hashlib.sha256((plugin_id or "anonymous").encode("utf-8")).hexdigest()[:32]
    artifact_root = (
        Path(workspace) / "output" / "plugin-artifacts" / plugin_storage_id / (run_id or "session")
        if workspace is not None
        else None
    )
    return CapabilityBroker(
        permissions=permissions,
        system_info=_system_info(config),
        state_store=state_store,
        run_id=run_id,
        dataset_reader=dataset_reader,
        network_client=network_client,
        input_files=input_files,
        artifact_root=artifact_root,
        secrets_allowlist=secrets_allowlist,
        secret_resolver=secret_resolver,
        audit_hook=audit_hook,
        plugin_id=plugin_id,
        plugin_author_fingerprint=plugin_author_fingerprint,
        plugin_state_schema=plugin_state_schema,
        project_scope=project_scope,
        trace_full=trace_full,
        daily_quota=daily_quota,
        egress_policy=egress_policy,
        resource_broker=resource_broker,
        render_broker=render_broker,
        surface_service=surface_service,
        progress_relay=progress_relay,
        foreground_service=foreground_service,
    )


class _SubprocessSessionHost:
    """会话生命周期持有者：懒 spawn + close() 收尾 + 能力代理桥接。"""

    def __init__(
        self,
        plugin_root: Path,
        entry_module: str,
        *,
        permissions: set[str],
        input_files: tuple[str, ...] = (),
        config: Any | None = None,
        timeout_seconds: float = 30.0,
        verified_bytes: bytes | None = None,
        state_store: Any | None = None,
        run_id: str = "",
        dataset_reader: Any | None = None,
        network_client: Any | None = None,
        plugin_id: str = "",
        plugin_author_fingerprint: str = "local",
        plugin_state_schema: int = 1,
        secrets_allowlist: tuple[str, ...] = (),
        secret_resolver: Any | None = None,
        audit_hook: Any | None = None,
        trace_full: bool = False,
        daily_quota: Any | None = None,
        egress_policy: str = "prompt",
    ) -> None:
        self._plugin_root = plugin_root
        self._entry_module = entry_module
        self._permissions = permissions
        self._input_files = input_files
        self._config = config
        self._timeout = timeout_seconds
        self._verified_bytes = verified_bytes
        self._state_store = state_store
        self._run_id = run_id
        self._dataset_reader = dataset_reader
        self._network_client = network_client
        self._plugin_id = plugin_id
        self._plugin_author_fingerprint = plugin_author_fingerprint
        self._plugin_state_schema = plugin_state_schema
        self._secrets_allowlist = secrets_allowlist
        self._secret_resolver = secret_resolver
        self._audit_hook = audit_hook
        self._trace_full = trace_full
        self._daily_quota = daily_quota
        self._egress_policy = egress_policy
        self._resource_broker = ResourceGrantBroker()
        self._render_broker = RenderBroker()
        self._surface_service: Any | None = None
        self._foreground_service: Any | None = None
        # U6（2026-09-24）：运行进度投递桥——由 GUI 侧声明式视图控制器绑定
        # （线程安全的一次投递，通常是 Qt 信号的 emit）；None 表示面板缺席。
        self._progress_relay: Any | None = None
        self._session: PluginSubprocessSession | None = None
        #: ``plugins.session_restart_on_error``（默认 False）：会话崩溃后是否重 spawn 一次。
        #: 在 ``_ensure`` 里按配置刷新；这里给初值，避免 ``_should_restart_after_failure`
        #: 在首次 ``call`` 之前被引用时抛 AttributeError。
        self._restart_on_error = False
        self._broker: CapabilityBroker | None = None
        self._call_lock = threading.RLock()

    @property
    def input_files(self) -> tuple[str, ...]:
        """manifest 声明的输入文件白名单（注入插件源入口时用于校验）。"""
        return self._input_files

    @property
    def permissions(self) -> set[str]:
        """manifest 声明的能力集合（入口交付前核对 ``files:read``）。"""
        return self._permissions

    def _ensure(self) -> tuple[PluginSubprocessSession, CapabilityBroker]:
        if self._session is None or self._session._proc is None:  # noqa: SLF001
            plugins_cfg = self._config.section("plugins") if self._config is not None else {}
            self._session = PluginSubprocessSession(
                self._plugin_root,
                self._entry_module,
                timeout_seconds=self._timeout,
                verified_bytes=self._verified_bytes,
                # A-P1-2：沙箱逃生 / 显式降级档由配置驱动，默认 fail-closed 裁决。
                sandbox_escape=bool(plugins_cfg.get("sandbox_escape", False)),
                allow_degraded_sandbox=bool(plugins_cfg.get("allow_degraded_sandbox", False)),
            )
            # ★ 2026-11-29：plugins.subprocess_memory_mb（默认 512）此前**零读取点**。
            #   接线后它真的会限制子进程内存 —— Windows 走 Job Object，
            #   Unix 走 resource.setrlimit(RLIMIT_AS)。
            if "subprocess_memory_mb" in plugins_cfg:
                try:
                    self._session._memory_limit_mb = int(plugins_cfg["subprocess_memory_mb"])
                except (TypeError, ValueError):
                    self._session._memory_limit_mb = None
            # plugins.session_restart_on_error（默认 False = 不重启，保持确定性）
            self._restart_on_error = bool(plugins_cfg.get("session_restart_on_error", False))
            self._session.start()
            self._broker = None  # 新建会话必重建 broker（run 依赖可能变化）
        if self._broker is None:
            self._broker = _build_broker(
                permissions=self._permissions,
                input_files=self._input_files,
                config=self._config,
                state_store=self._state_store,
                run_id=self._run_id,
                dataset_reader=self._dataset_reader,
                network_client=self._network_client,
                secrets_allowlist=self._secrets_allowlist,
                secret_resolver=self._secret_resolver,
                audit_hook=self._audit_hook,
                plugin_id=self._plugin_id,
                plugin_author_fingerprint=self._plugin_author_fingerprint,
                plugin_state_schema=self._plugin_state_schema,
                trace_full=self._trace_full,
                daily_quota=self._daily_quota,
                egress_policy=self._egress_policy,
                resource_broker=self._resource_broker,
                render_broker=self._render_broker,
                surface_service=self._surface_service,
                foreground_service=self._foreground_service,
                progress_relay=self._progress_relay,
            )
        assert self._broker is not None
        return self._session, self._broker

    def call(self, operation: str, payload: dict[str, Any]) -> dict[str, Any]:
        # 一个 JSON-RPC 会话同一时刻只能有一个在途请求；多线程抓取与 hook
        # 可能共享同一插件 host，因此在宿主侧串行化帧读写。
        payload = self._with_run_id(operation, payload)
        with self._call_lock:
            session, broker = self._ensure()
            try:
                return drive_loop(session, broker, operation, payload, timeout_seconds=0)
            except RuntimeError as exc:
                if not self._should_restart_after_failure(exc):
                    raise
                # ★ 2026-11-29：``plugins.session_restart_on_error`` 此前**零读取点**。
                #   它在 config_defaults 里声明为「会话崩溃后是否自动重 spawn
                #   （默认否，保持确定性）」，但适配器从不重启 —— 于是这个键
                #   其实**无法开启**，注释与实现不一致。
                #
                #   现在它在显式配置为 true 时真的会重启**一次**：
                #   - 只重试一次（不是无限重试，否则崩溃会变成慢循环）；
                #   - 只对**会话已死**的 E_RESOURCE 重试（协议错误/插件内部异常
                #     重来一次结果一样，重试只会掩盖根因）；
                #   - 默认 false ⇒ 行为与修前逐字一致（既有测试不受影响）。
                self._discard_dead_session()
                session, broker = self._ensure()
                return drive_loop(session, broker, operation, payload, timeout_seconds=0)

    def _should_restart_after_failure(self, exc: RuntimeError) -> bool:
        """是否应该丢掉死会话重来一次。"""
        if not self._restart_on_error:
            return False
        # 只认「会话已经死了」这一类：协议错误 / 插件内部异常重来一次结果一样。
        message = str(exc)
        return message.startswith("E_RESOURCE:") and (
            "意外退出" in message or "会话已终止" in message or "通信失败" in message
        )

    def _discard_dead_session(self) -> None:
        """丢掉已死的会话（不调用 ``session.end`` —— 它已经死了，再发帧只会抛）。"""
        if self._session is not None:
            try:
                self._session._kill()  # noqa: SLF001 - 会话已死，直接回收
            except Exception:  # noqa: BLE001 - 回收失败不该阻断重试
                pass
            self._session = None
        if self._broker is not None:
            try:
                self._broker.close()
            except Exception:  # noqa: BLE001
                pass
            self._broker = None

    def _with_run_id(self, operation: str, payload: dict[str, Any]) -> dict[str, Any]:
        """给**运行期操作**补上本次 run 的标识（issue #74 §6）。

        此前只有 ``processor.process`` 的载荷带 ``run_id``，``source.seed`` / ``fetcher.fetch``
        / ``hook.*`` 都不知道自己在哪一次 run 里 ⇒ 插件只能把报告跨运行累积。

        语义边界（显式声明）：``state`` 仍是**跨 run** 的——增量抓取依赖它（已下载集合）；
        本次要修的是「报告/统计按 run 分桶」，那需要的是 **run 标识**而不是隔离的存储。
        宿主只交付标识，分桶由插件决定。

        ``view.*`` / ``resource.*`` 是宿主生命周期操作（可能在任何 run 之外发生），不带该字段。
        """
        if not self._run_id or "run_id" in payload or _is_host_lifecycle_operation(operation):
            return payload
        return {**payload, "run_id": self._run_id}

    def invalidate_broker(self) -> None:
        """Rebind host-owned run/config/state context without leaking open streams."""

        if self._broker is not None:
            self._broker.close()
        self._broker = None

    def bind_runtime(self, *, config: Any, state_store: Any) -> None:
        self._config = config
        self._state_store = state_store
        self.invalidate_broker()

    def bind_run(self, run_id: str) -> None:
        if run_id != self._run_id:
            self._run_id = run_id
            self.invalidate_broker()

    def grant_directory(self, path: str | Path, *, label: str = "") -> str:
        """Create a host-authorized directory grant for this plugin only."""

        return self._resource_broker.grant_directory(path, label=label)

    def bind_surface(self, service: Any | None) -> None:
        self._surface_service = service
        self.invalidate_broker()

    def bind_foreground_surface(self, service: Any | None) -> None:
        """绑定前景层服务（`surface.foreground.*`）。解绑传 None。

        与 `bind_surface` 分开而不是加参数：两者生命周期独立，
        一个插件可以有背景没前景（或相反），合成一个方法会让解绑语义含糊。
        """
        self._foreground_service = service
        self.invalidate_broker()

    def bind_progress_relay(self, relay: Any | None) -> None:
        """U6：绑定/解绑运行进度投递桥（解绑传 None）。"""
        self._progress_relay = relay
        self.invalidate_broker()

    def close(self) -> None:
        with self._call_lock:
            if self._broker is not None:
                self._broker.close()
            if self._session is not None:
                self._session.end()
                self._session = None
            self._broker = None
            self._render_broker.close()

    def __del__(self) -> None:  # pragma: no cover - 兜底清理
        try:
            self.close()
        except Exception:  # noqa: BLE001
            pass


def request_to_dict(request: CrawlRequest) -> dict[str, Any]:
    """CrawlRequest → JSON 可传 dict（body 经 base64）。"""
    return {
        "url": request.url,
        "method": request.method,
        "headers": dict(request.headers),
        "body_b64": base64.b64encode(request.body).decode("ascii") if request.body else None,
        "kind": request.kind,
        "render": request.render,
        "priority": request.priority,
        "depth": request.depth,
        "parent_url": request.parent_url,
        "meta": dict(request.meta),
    }


def dict_to_request(payload: dict[str, Any]) -> CrawlRequest:
    """dict → CrawlRequest（容错：缺失字段回退默认值）。"""
    body = payload.get("body_b64")
    return CrawlRequest(
        url=str(payload.get("url", "")),
        method=str(payload.get("method", "GET")),
        headers={str(k): str(v) for k, v in (payload.get("headers") or {}).items()},
        body=base64.b64decode(body) if body else None,
        kind=str(payload.get("kind", "page")),
        render=bool(payload.get("render", False)),
        priority=float(payload.get("priority", 0.0)),
        depth=int(payload.get("depth", 0)),
        parent_url=payload.get("parent_url"),
        meta=dict(payload.get("meta") or {}),
    )


def dict_to_result(payload: dict[str, Any], request: CrawlRequest) -> FetchResult:
    """dict → FetchResult（body 经 base64）。"""
    body = payload.get("body_b64")
    return FetchResult(
        request=request,
        final_url=str(payload.get("url", payload.get("final_url", request.url))),
        status=int(payload.get("status", 200)),
        headers={str(k): str(v) for k, v in (payload.get("headers") or {}).items()},
        body=base64.b64decode(body) if body else b"",
        elapsed_seconds=float(payload.get("elapsed_seconds", 0.0)),
        meta=dict(payload.get("meta") or {}),
    )


def result_to_dict(result: FetchResult, *, include_body: bool = True) -> dict[str, Any]:
    """FetchResult → JSON 可传 dict；hook 场景可只传摘要而不复制正文。"""
    request_payload = request_to_dict(result.request)
    request_payload["headers"] = _redact_headers(request_payload["headers"])
    # processor 需要响应正文，但不需要可能包含表单或密钥的原始请求体。
    request_payload.pop("body_b64", None)
    payload: dict[str, Any] = {
        "request": request_payload,
        "final_url": result.final_url,
        "status": result.status,
        "headers": _redact_headers(result.headers),
        "elapsed_seconds": result.elapsed_seconds,
        "meta": dict(result.meta),
        "content_type": result.content_type,
        "content_hash": result.content_hash,
        "body_bytes": len(result.body),
    }
    if include_body:
        payload["body_b64"] = base64.b64encode(result.body).decode("ascii")
    return payload


def dict_to_record(payload: dict[str, Any]) -> ExtractedRecord:
    return ExtractedRecord(
        source_url=str(payload.get("source_url", "")),
        record_type=str(payload.get("record_type", "record")),
        data=dict(payload.get("data") or {}),
        evidence=dict(payload.get("evidence") or {}),
    )


def record_to_dict(record: ExtractedRecord) -> dict[str, Any]:
    return {
        "source_url": record.source_url,
        "record_type": record.record_type,
        "data": dict(record.data),
        "evidence": dict(record.evidence),
    }


def _redact_headers(headers: dict[str, Any]) -> dict[str, str]:
    return {
        str(key): "<redacted>" if str(key).casefold() in _SENSITIVE_HEADERS else str(value)
        for key, value in headers.items()
    }


def _hook_json_value(value: Any) -> Any:
    """把生命周期上下文收敛为无宿主引用、无认证头的 JSON 数据。"""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, bytes):
        return {"bytes": len(value)}
    if isinstance(value, Path):
        return value.name
    if isinstance(value, BaseException):
        return {"type": type(value).__name__, "message": str(value)}
    if isinstance(value, CrawlRequest):
        payload = request_to_dict(value)
        payload["headers"] = _redact_headers(payload["headers"])
        payload.pop("body_b64", None)
        return payload
    if isinstance(value, FetchResult):
        payload = result_to_dict(value, include_body=False)
        payload["headers"] = _redact_headers(payload["headers"])
        payload["request"] = _hook_json_value(value.request)
        return payload
    if isinstance(value, ExtractedRecord):
        return record_to_dict(value)
    if isinstance(value, dict):
        return {str(key): _hook_json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_hook_json_value(item) for item in value]
    if is_dataclass(value) and not isinstance(value, type):
        return _hook_json_value(asdict(value))
    # pipeline/state/config 等宿主对象不得越过隔离边界。
    return {"type": type(value).__name__}


class SubprocessSourceAdapter:
    """契约 2 source：``seed()`` 经会话调用 ``handle("source.seed", ...)``。

    工厂形态兼容 pipeline：``registry.sources[name](config)`` 传入 config 时
    以 config 覆盖构造参数（懒绑定）。也支持直接传入 config 实例。
    """

    def __init__(
        self,
        host: _SubprocessSessionHost,
        config: Any | None = None,
    ) -> None:
        self._host = host
        # pipeline 以工厂方式调用时传入 config——记录但不重建会话（host 已持有）
        if config is not None:
            self._host._config = config

    def seed(self) -> list[CrawlRequest]:
        payload: dict[str, Any] = {}
        cfg = self._host._config
        if cfg is not None and hasattr(cfg, "section"):
            section = cfg.section("source")
            payload["config"] = dict(section) if isinstance(section, dict) else {}
            workspace = getattr(cfg, "workspace", None)
            if workspace is not None:
                payload["workspace"] = str(workspace)
            # 文件型插件源：入口必须解析为**工作区内**的绝对路径，命中 manifest 的
            # input_files 白名单，且插件已声明 files:read；越界拒绝（见 issue #74/#75
            # 与 docs/PLUGIN_CONTRACT.md「source.seed 载荷」）。
            if isinstance(section, dict):
                declared = self._host.input_files
                file_path, files = resolve_input_entries(
                    section.get("file") or section.get("input_file"),
                    section.get("files"),
                    workspace=workspace,
                    declared=declared,
                )
                if file_path is None and not files:
                    if declared:
                        raise PolicyBlockedError(
                            f"plugin declares input_files {list(declared)} but the task configures "
                            "no source.file / source.files entry"
                        )
                else:
                    if "files:read" not in self._host.permissions:
                        raise PolicyBlockedError(
                            "plugin source input entries require the files:read permission; "
                            "declare it in plugin.yaml together with input_files"
                        )
                    if file_path is not None:
                        payload["file_path"] = file_path
                    if files:
                        payload["files"] = files
        result = self._host.call("source.seed", payload)
        raw = result.get("requests", [])
        if not isinstance(raw, list):
            return []
        return [dict_to_request(item) for item in raw if isinstance(item, dict)]

    def close(self) -> None:
        self._host.close()


class SubprocessFetcherAdapter:
    """契约 2 fetcher：``fetch(request)`` 经会话调用 ``handle("fetcher.fetch", ...)``。"""

    def __init__(self, host: _SubprocessSessionHost, config: Any | None = None) -> None:
        self._host = host
        if config is not None:
            self._host._config = config

    def fetch(self, request: CrawlRequest) -> FetchResult:
        payload = {"request": request_to_dict(request)}
        result = self._host.call("fetcher.fetch", payload)
        return dict_to_result(result, request)

    def close(self) -> None:
        self._host.close()


class SubprocessProcessorAdapter:
    """契约 2 processor/parser/extractor：``process(result)`` 纯数据桥接。"""

    def __init__(
        self,
        host: _SubprocessSessionHost,
        config: Any | None = None,
        options: dict[str, Any] | None = None,
        *,
        operation: str = "processor.process",
    ) -> None:
        self._host = host
        self._operation = operation
        self._options = dict(options or {})
        if config is not None:
            self._host._config = config

    def process(self, result: FetchResult) -> ProcessResult:
        response = self._host.call(
            self._operation,
            {"result": result_to_dict(result), "options": self._options},
        )
        raw_records = response.get("records", [])
        raw_requests = response.get("requests", [])
        if not isinstance(raw_records, list) or not isinstance(raw_requests, list):
            raise TypeError(f"{self._operation} 必须返回 records/requests 数组")
        return ProcessResult(
            records=[dict_to_record(item) for item in raw_records if isinstance(item, dict)],
            requests=[dict_to_request(item) for item in raw_requests if isinstance(item, dict)],
            artifact_path=(
                str(response["artifact_path"])
                if response.get("artifact_path") is not None
                else None
            ),
        )

    def close(self) -> None:
        self._host.close()


class SubprocessAuthProviderAdapter:
    """契约 2 auth_provider：准备请求，但不暴露宿主配置或网络客户端。"""

    def __init__(
        self,
        host: _SubprocessSessionHost,
        config: Any | None = None,
        options: dict[str, Any] | None = None,
    ) -> None:
        self._host = host
        self._options = dict(options or {})
        if config is not None:
            self._host._config = config

    def prepare(self, request: CrawlRequest) -> CrawlRequest | None:
        request_payload = request_to_dict(request)
        request_payload["headers"] = _redact_headers(request_payload["headers"])
        request_payload.pop("body_b64", None)
        request_payload["body_bytes"] = len(request.body or b"")
        request_payload["body_sha256"] = hashlib.sha256(request.body or b"").hexdigest()
        response = self._host.call(
            "auth.prepare",
            {"request": request_payload, "options": self._options},
        )
        prepared = response.get("request")
        if prepared is None:
            return None
        if not isinstance(prepared, dict):
            raise TypeError("auth.prepare 的 request 必须是对象或 null")
        prepared_request = dict_to_request(prepared)
        merged_headers = dict(request.headers)
        for key, value in prepared_request.headers.items():
            if str(key).casefold() in _SENSITIVE_HEADERS and value == "<redacted>":
                continue
            merged_headers[str(key)] = str(value)
        return replace(
            prepared_request,
            headers=merged_headers,
            body=(prepared_request.body if "body_b64" in prepared else request.body),
        )

    def close(self) -> None:
        self._host.close()


class SubprocessTransformerAdapter:
    """契约 2 transformer：逐条记录转换，返回 record/data/null。"""

    def __init__(
        self,
        host: _SubprocessSessionHost,
        config: Any | None = None,
        options: dict[str, Any] | None = None,
    ) -> None:
        self._host = host
        self._options = dict(options or {})
        if config is not None:
            self._host._config = config

    def transform(self, record: ExtractedRecord) -> ExtractedRecord | dict[str, Any] | None:
        response = self._host.call(
            "transformer.transform",
            {"record": record_to_dict(record), "options": self._options},
        )
        transformed = response.get("record")
        if transformed is not None:
            if not isinstance(transformed, dict):
                raise TypeError("transformer.transform 的 record 必须是对象")
            return dict_to_record(transformed)
        data = response.get("data")
        if data is not None and not isinstance(data, dict):
            raise TypeError("transformer.transform 的 data 必须是对象")
        return data

    def close(self) -> None:
        self._host.close()


class SubprocessExporterAdapter:
    """契约 2 exporter；记录读取仍必须通过 ``records.read`` 能力代理。"""

    def __init__(self, host: _SubprocessSessionHost) -> None:
        self._host = host

    def __call__(
        self,
        config: Any,
        state: Any,
        run_id: str,
        options: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self._host._config = config
        self._host._state_store = state
        self._host._run_id = run_id
        self._host.invalidate_broker()
        return self._host.call(
            "exporter.export",
            {"run_id": run_id, "options": dict(options or {})},
        )

    def close(self) -> None:
        self._host.close()


class SubprocessHookAdapter:
    """将宿主生命周期事件转换为 ``handle('hook.<event>', payload)``。"""

    def __init__(self, host: _SubprocessSessionHost) -> None:
        self._host = host

    def callback(self, event: str) -> Any:
        def dispatch(**context: Any) -> dict[str, Any]:
            pipeline = context.get("pipeline")
            if pipeline is not None:
                self._host._state_store = getattr(pipeline, "state", self._host._state_store)
                self._host._config = getattr(pipeline, "config", self._host._config)
            run_id = context.get("run_id")
            if run_id is not None and str(run_id) != self._host._run_id:
                self._host._run_id = str(run_id)
                self._host.invalidate_broker()
            return self._host.call(
                f"hook.{event}",
                {key: _hook_json_value(value) for key, value in context.items()},
            )

        return dispatch

    def close(self) -> None:
        self._host.close()


class SubprocessResourceProviderAdapter:
    """Generic Contract 2 resource provider entrypoint."""

    def __init__(self, host: _SubprocessSessionHost) -> None:
        self._host = host

    def inventory(self, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        return self._host.call("resource.inventory", dict(payload or {}))

    def action(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._host.call("resource.action", dict(payload))

    def close(self) -> None:
        self._host.close()


class SubprocessViewAdapter:
    """Host-rendered declarative view backed by a Contract 2 subprocess."""

    def __init__(self, host: _SubprocessSessionHost) -> None:
        self._host = host

    def describe(self) -> dict[str, Any]:
        response = self._host.call("view.describe", {})
        descriptor = response.get("view", response)
        return validate_view_descriptor(descriptor)

    def action(self, action: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        response = self._host.call(
            "view.action",
            {"action": str(action), "payload": dict(payload or {})},
        )
        if "view" in response:
            response = dict(response)
            response["view"] = validate_view_descriptor(response["view"])
        return response

    def grant_directory(self, path: str | Path, *, label: str = "") -> str:
        return self._host.grant_directory(path, label=label)

    def discover_directory(self, kind: str, identifier: str) -> str:
        return self._host._resource_broker.discover_directory(kind, identifier)

    def bind_surface(self, service: Any | None) -> None:
        self._host.bind_surface(service)

    def bind_progress_relay(self, relay: Any | None) -> None:
        self._host.bind_progress_relay(relay)

    def close(self) -> None:
        self._host.close()
