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
from typing import TYPE_CHECKING, Any

from ..core.errors import PolicyBlockedError
from ..core.extraction_diagnostic import empty_extraction_diagnostic
from ..core.models import CrawlRequest, ExtractedRecord, FetchResult, ProcessResult
from ..core.plugin_record_batch import BatchProducer, PreparedBatch, decode_batch
from .plugin_broker import CapabilityBroker, drive_loop
from .plugin_broker_contracts import E_CONTRACT
from .plugin_contracts import CONTRACT2_HOOK_EVENTS
from .plugin_declarative import validate_view_descriptor
from .plugin_input_paths import resolve_input_entries
from .plugin_render import RenderBroker
from .plugin_resources import ResourceGrantBroker
from .plugin_sandbox import PluginSubprocessSession

if TYPE_CHECKING:
    from ..quality.delivery_privacy import DeliveryPrivacy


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


# ============================================================================
# 宿主操作名清单（唯一真源）
# ============================================================================
#
# ★ 2026-12-05（B2-2）：宿主按 plugin_types 只发**固定**操作名。此前这套清单
#   只以字面量散落在各 adapter 的 self._host.call("<op>", ...) 里，于是
#   「宿主会发什么」这件事没有任何可引用、可断言的地方 —— 市场侧门禁因此**无法**
#   校验「插件的 handle 认不认宿主会发的操作」。
#
#   本表把清单显式化，但它**不是第二份手抄**：每一个操作名都必须能在本文件里
#   找到对应的 _host.call(...) 字面量，由
#   tests/unit/plugin/test_host_operation_map.py 双向锁死
#   （表里有而代码里没有 ⇒ 红；代码里有而表里没有 ⇒ 红）。改了 adapter 的调用
#   就必须改这张表，反之亦然。
#
# hook 类型展开成 CONTRACT2_HOOK_EVENTS 里的**每一个**事件：宿主注册 hook
# 适配器时对全部 10 个事件各注册一次回调（见 plugin_loader），所以一个声明
# hook 的插件会被发到全部 10 个事件，而不是它感兴趣的那一个。
HOST_OPERATION_BY_PLUGIN_TYPE: dict[str, tuple[str, ...]] = {
    "source": ("source.seed",),
    "fetcher": ("fetcher.fetch",),
    "processor": ("processor.process",),
    "parser": ("parser.process",),
    "extractor": ("extractor.process",),
    "auth_provider": ("auth.prepare",),
    "transformer": ("transformer.transform",),
    "exporter": ("exporter.export",),
    "hook": tuple(f"hook.{event}" for event in CONTRACT2_HOOK_EVENTS),
    "resource_provider": ("resource.inventory",),
    "view": ("view.describe",),
}


# ============================================================================
# 「插件没有处理这个操作」的判据
# ============================================================================
#
# 宿主对未知操作**不判错**（实测 37 个已发布插件里 24 个的 handle 不认宿主会发的
# 任何操作名）：插件把操作名原样回显、或返回 {}，宿主一律当成功 ——
# processor 侧 response.get("records", []) 得空列表、source 侧得**零种子**。
# 症状是「一条记录都没抽到」「导出器没产出」，看起来像站点没数据，而根因是接线断了。
#
# ★ 判据必须**窄**：合法的空结果绝不能被误判成未处理。下面四种形态里只有前三种
#   是「未处理」，第四种是**合法空结果**：
#
#   ① {"operation": <回显的操作名>}      → 未处理（插件原样吐回操作名）。
#      判据要求该键的**值等于本次调用的操作名**（或为 None/非字符串）：
#      插件若把 operation 当普通业务字段返回另一个值，不算未处理。
#   ② {"handled": False}                → 未处理（显式声明）。
#   ③ {"error": "unsupported_operation"} → 未处理（显式声明）；
#      另认 {"error": {"code": "unsupported_operation"}}（document-workbench 形态）。
#   ④ {}（空 dict）                     → 未处理（chronicle-capsule / signal-sieve
#      的「不认这个操作就 return {}」）。
#
#   ✗ {"records": [], "requests": []} 是**合法空结果** —— 页面真的没数据。
#     只要响应里出现了任何契约载荷键（见 _CONTRACT_PAYLOAD_KEYS），它就**不是**
#     空 dict，一律按已处理放行 —— 哪怕所有数组都是空的。
#
# 为什么不能用「响应里没有 records」当判据：那会把合法空结果全判成未处理。
# 为什么不能用「响应为空」以外的任何启发式：只有「连一个契约键都没有」才是真空白。
#
# ★★ **两条必须显式豁免的通道**（实测，否则会打断正在正常工作的插件）：
#
#   (a) ``transformer.transform`` 返回**空对象是契约明文承诺**的「保持原记录」
#       （docs/PLUGIN_CONTRACT.md:193）。故 transformer 通道**不查空 dict** ——
#       只有显式声明（回显操作名 / handled:False / unsupported_operation）才算未处理。
#
#   (b) ``hook.<event>``：**未声明 hook_events 的旧插件对全部事件注册回调**（plugin_loader），
#       而插件只订阅其中几个。所以「插件不认这个事件」是**正常**的，不是接线错误：
#       实测 tideprint-gate 在 ``hook.before_fetch`` 里遇到非 GET / 未知 URL 就
#       ``return {}``（它是「这个事件我不发表意见」，不是「我不认这个操作」）。
#       因此 hook 通道**只认显式声明**，空 dict 放行。
#       ⇒ 代价：hook 通道的「回显」形态仍判红（notify-webhook 只认
#       ``hook.task_finished``，宿主发的 10 个事件全被回显）—— 那正是要暴露的缺口。

#: 响应里出现其中任一键即视为「插件确实处理了这次调用」。
#:
#: ★ 这张表只用于**排除**（避免把合法空结果判成未处理），不用于肯定判定 ——
#:   未处理的判定是「空 dict」或「显式声明未处理」，两者都不依赖本表。
#:   未列出的键会落到 _looks_unhandled 的 operation / handled / error
#:   三条显式规则上，规则都没命中且 dict 非空 ⇒ 一律按**已处理**放行（宁可漏判也不误判）。
_CONTRACT_PAYLOAD_KEYS = frozenset(
    {
        # processor / parser / extractor
        "records",
        "requests",
        "artifact_path",
        # source
        "file_path",
        "files",
        # auth_provider
        "request",
        # transformer
        "record",
        "data",
        # exporter
        "artifact",
        "summary",
        "run_id",
        "format",
        # view / resource_provider
        "view",
        "items",
        "count",
        "message",
        # hook
        "payload",
        "fetch_advice",
        "persistent_change",
        "status",
        "scope",
        "counts",
        "tracked_urls",
        # 诊断 / 自检类返回（document-workbench 等）
        "ok",
        "problems",
    }
)

#: 显式声明「不支持该操作」的错误取值。
_UNSUPPORTED_OPERATION_MARKERS = frozenset({"unsupported_operation", "unsupported operation"})

#: **空 dict 不算未处理**的通道前缀（见上方 (a) (b) 两条豁免的判据说明）。
#:
#: ★ 精确匹配前缀而不是整张操作表：这两条豁免各自有独立的契约理由
#:   （transformer 的「保持原记录」是文档明文；hook 的「事件订阅是可选的」是
#:   宿主注册方式决定的），合在一起写成一张「宽松表」会掩盖理由。
_EMPTY_RESPONSE_ALLOWED_PREFIXES = ("transformer.", "hook.")


def _looks_unhandled(operation: str, response: dict[str, Any]) -> bool:
    """插件这次调用是否**根本没有处理** operation。

    见上方判据说明。四种形态里前三种（回显操作名 / handled: False /
    unsupported_operation / 空 dict）判为未处理；{"records": [], "requests": []}
    这类**合法空结果**必须返回 False。

    ``transformer.*`` 与 ``hook.*`` 另有豁免（空 dict 放行）—— 理由见上方
    (a) (b)，不要在别的通道上顺手放宽。

    本函数只回答「是不是未处理」，**不抛异常** —— 抛由调用方按各自通道的语义决定
    （source/processor/... 都要抛，但错误信息里要带上各自的操作名）。
    """
    if not isinstance(response, dict):  # 协议层已保证是 dict；这里只做防御
        return False
    # ② 显式 handled=False
    if response.get("handled") is False:
        return True
    # ③ 显式 unsupported_operation（字符串形态与 {"code": ...} 形态）
    error = response.get("error")
    if isinstance(error, str) and error.strip().casefold() in _UNSUPPORTED_OPERATION_MARKERS:
        return True
    if isinstance(error, dict):
        code = error.get("code")
        if isinstance(code, str) and code.strip().casefold() in _UNSUPPORTED_OPERATION_MARKERS:
            return True
    # ① 回显操作名：值必须**就是本次操作名**（None / 非字符串也算回显）
    if "operation" in response:
        echoed = response.get("operation")
        if echoed is None or not isinstance(echoed, str) or echoed == operation:
            return True
    # ④ 空 dict（连一个契约键都没有）—— 但 transformer / hook 通道豁免
    if not response:
        return not operation.startswith(_EMPTY_RESPONSE_ALLOWED_PREFIXES)
    # 其余一律按已处理放行（含合法空结果 {"records": [], "requests": []}）
    return False


def _require_handled(operation: str, response: dict[str, Any]) -> dict[str, Any]:
    """未处理即抛 E_CONTRACT；已处理则原样返回响应。

    ★ 错误信息必须能**直接指导修哪一边**：点明宿主发的操作名、插件实际回了什么形态，
    以及「manifest 的 plugin_types 与 handle 的分支对不上」这一根因。
    """
    if not _looks_unhandled(operation, response):
        return response
    raise RuntimeError(
        f"{E_CONTRACT}: 插件没有处理操作 {operation!r}（响应形态={sorted(response)}）。"
        "宿主按 manifest 的 plugin_types 发起该操作，而插件的 handle() 没有对应分支 —— "
        "表现为静默零产出。请让 handle() 认这个操作名，或修正 manifest 的 plugin_types。"
    )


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
    temp_root: Path | None = None,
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
    delivery_view: DeliveryPrivacy | None = None,
) -> CapabilityBroker:
    from ..quality.delivery_privacy import delivery_privacy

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
    exact_project_inputs = False
    if "files:read" in permissions and input_files and config is not None and hasattr(config, "section"):
        source = config.section("source")
        if isinstance(source, dict) and source.get("kind") == plugin_id:
            # Give the broker the very same canonical configured files as the
            # source adapter; manifest globs are a guard, not filesystem grants.
            one, many = resolve_input_entries(
                source.get("file") or source.get("input_file"),
                source.get("files"), workspace=workspace, declared=input_files,
            )
            input_files = tuple(dict.fromkeys(([one] if one is not None else []) + many))
            exact_project_inputs = True
    return CapabilityBroker(
        permissions=permissions,
        system_info=_system_info(config),
        state_store=state_store,
        run_id=run_id,
        dataset_reader=dataset_reader,
        network_client=network_client,
        input_files=input_files,
        exact_project_inputs=exact_project_inputs,
        temp_root=temp_root,
        artifact_root=artifact_root,
        secrets_allowlist=secrets_allowlist,
        secret_resolver=secret_resolver,
        audit_hook=audit_hook,
        plugin_id=plugin_id,
        plugin_author_fingerprint=plugin_author_fingerprint,
        plugin_state_schema=plugin_state_schema,
        project_scope=project_scope,
        delivery_view=delivery_view,
        privacy_provider=(lambda: delivery_privacy(config, sharing=True)) if config is not None else None,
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
        batch_producer: BatchProducer | None = None,
        plugin_author_fingerprint: str = "local",
        plugin_state_schema: int = 1,
        secrets_allowlist: tuple[str, ...] = (),
        secret_resolver: Any | None = None,
        audit_hook: Any | None = None,
        trace_full: bool = False,
        daily_quota: Any | None = None,
        egress_policy: str = "prompt",
        dependency_roots: tuple[Path, ...] = (),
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
        self.batch_producer = batch_producer
        self._plugin_author_fingerprint = plugin_author_fingerprint
        self._plugin_state_schema = plugin_state_schema
        self._secrets_allowlist = secrets_allowlist
        self._secret_resolver = secret_resolver
        self._audit_hook = audit_hook
        self._trace_full = trace_full
        self._daily_quota = daily_quota
        self._egress_policy = egress_policy
        #: 依赖根（**只读**）：由 plugin_dep_roots 解析并校验过的绝对目录。
        #: 只进 Landlock/Seatbelt 的读集合，永不进可写根（_RUNTIME_ROOTS_ENV）。
        self._dependency_roots = tuple(dependency_roots)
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
        self._delivery_view: DeliveryPrivacy | None = None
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
            # ★ 依赖根（只读）按**属性注入**而不是构造参数：
            #   PluginSubprocessSession 的构造签名不在本任务写作用域内，而
            #   `_memory_limit_mb` 已经是同一形态的先例（宿主在 start() 之前赋值）。
            #   消费端（把根 append 进 OMNICRAWL_PLUGIN_RUNTIME_READ_ROOTS 并在
            #   子进程 sys.path.insert）见交付报告的「需要别人配合」一节 ——
            #   在那一端接线之前，这里只是把已校验的根**如实交付**到会话对象上。
            self._session._dependency_roots = self._dependency_roots  # noqa: SLF001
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
                # Use the same private root already mounted for this worker.
                temp_root=getattr(self._session, "_owned_temp_root", None),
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
                delivery_view=self._delivery_view,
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
    return _request_payload(request, summary=False)


def _request_payload(request: CrawlRequest, *, summary: bool) -> dict[str, Any]:
    """Keep the fetcher's full wire format; never encode a body just to discard it."""
    body = request.body
    if summary and isinstance(body, bytes):
        # Other inputs retain the encoder's existing buffer validation.
        body = None
    payload: dict[str, Any] = {
        "url": request.url,
        "method": request.method,
        "headers": dict(request.headers),
        "body_b64": base64.b64encode(body).decode("ascii") if body else None,
        "kind": request.kind,
        "render": request.render,
        "priority": request.priority,
        "depth": request.depth,
        "parent_url": request.parent_url,
        "meta": dict(request.meta),
    }
    if summary:
        del payload["body_b64"]
        payload["headers"] = _redact_headers(payload["headers"])
    return payload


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
    payload: dict[str, Any] = {
        "request": _request_payload(result.request, summary=True),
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
        return _request_payload(value, summary=True)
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
        result = _require_handled("source.seed", self._host.call("source.seed", payload))
        raw = result.get("requests", [])
        if not isinstance(raw, list):
            return []
        return [dict_to_request(item) for item in raw if isinstance(item, dict)]

    def discover(self, _result: FetchResult) -> list[CrawlRequest]:
        """Contract 2 sources seed only; processors may emit scoped follow-up requests."""
        return []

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
        result = _require_handled("fetcher.fetch", self._host.call("fetcher.fetch", payload))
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

    def verified_batch_producer(self, selection: tuple[str, str]) -> BatchProducer:
        """Return the strict loader identity without opening a worker or processing any input."""
        producer = self._host.batch_producer
        name, dataset = selection
        if (self._operation != "processor.process" or producer is None or producer.plugin_id != name
                or dataset not in producer.datasets or self._host.permissions):
            # In particular, reject a records:write producer BEFORE a worker
            # gets to run: detecting a second channel afterwards is too late.
            raise ValueError("E_CONTRACT: selected batch requires a verified, permission-free producer declaration")
        return producer

    def process_batch(self, result: FetchResult, selection: tuple[str, str], run_id: str) -> PreparedBatch:
        producer = self.verified_batch_producer(selection)
        _, dataset = selection
        try:
            response = self._host.call(self._operation, {
                "result": result_to_dict(result), "options": self._options,
                "record_batch_offer": {"version": 1, "dataset": dataset},
            })
        except PolicyBlockedError:
            raise
        except Exception as exc:
            # Never echo untrusted worker exceptions or business contents.
            code = "E_UNSUPPORTED_ENV" if str(exc).startswith("E_UNSUPPORTED_ENV:") else "E_CONTRACT"
            raise RuntimeError(f"{code}: selected record_batch worker did not complete") from None
        return decode_batch(response, producer, dataset, result, run_id)

    def process(self, result: FetchResult) -> ProcessResult:
        response = _require_handled(
            self._operation,
            self._host.call(
                self._operation,
                {
                    "result": result_to_dict(result), "options": self._options,
                    **({"extraction_diagnostic_version": 1} if self._operation == "extractor.process" else {}),
                },
            ),
        )
        if "record_batch" in response:
            raise ValueError("E_CONTRACT: unused or mixed record_batch output")
        if not {"records", "requests", "artifact_path"}.intersection(response):
            raise TypeError(f"{self._operation} must return a processor result")
        raw_records = response.get("records", [])
        raw_requests = response.get("requests", [])
        if not isinstance(raw_records, list) or not isinstance(raw_requests, list):
            raise TypeError(f"{self._operation} 必须返回 records/requests 数组")
        if not all(isinstance(row, dict) for row in raw_records) or not all(isinstance(row, dict) for row in raw_requests):
            raise TypeError(f"{self._operation} records/requests entries must be objects")
        has_output = bool(raw_records or raw_requests or response.get("artifact_path") is not None)
        diagnostic: dict[str, str | int] | None = None
        if "extraction_diagnostic" in response:
            if has_output:
                raise ValueError("extraction_diagnostic is only valid for empty outcomes")
            diagnostic = empty_extraction_diagnostic(response["extraction_diagnostic"])
        elif not has_output and self._operation in {"extractor.process", "parser.process", "processor.process"}:
            # A business filter or absent markup can yield no records even
            # when the entity still exists. Positive evidence is required to
            # turn an empty collection into a confirmed absence.
            diagnostic = {"reason": "unspecified_empty"}
        return ProcessResult(
            records=[dict_to_record(item) for item in raw_records],
            requests=[dict_to_request(item) for item in raw_requests],
            extraction_diagnostic=diagnostic,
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
        request_payload = _request_payload(request, summary=True)
        request_payload["body_bytes"] = len(request.body or b"")
        request_payload["body_sha256"] = hashlib.sha256(request.body or b"").hexdigest()
        response = _require_handled(
            "auth.prepare",
            self._host.call(
                "auth.prepare",
                {"request": request_payload, "options": self._options},
            ),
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
        response = _require_handled(
            "transformer.transform",
            self._host.call(
                "transformer.transform",
                {"record": record_to_dict(record), "options": self._options},
            ),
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
        from ..quality.delivery_privacy import delivery_privacy

        with self._host._call_lock:
            self._host._config = config
            self._host._state_store = state
            self._host._run_id = run_id
            policy = delivery_privacy(config)
            self._host._delivery_view = policy if policy.enabled else None
            self._host.invalidate_broker()
            try:
                return _require_handled(
                    "exporter.export",
                    self._host.call("exporter.export", {"run_id": run_id, "options": dict(options or {})}),
                )
            finally:
                self._host._delivery_view = None
                self._host.invalidate_broker()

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
            operation = f"hook.{event}"
            payload = {key: _hook_json_value(value) for key, value in context.items()}
            if event == "before_export" and self._host._config is not None:
                options = self._host._config.section("plugins").get("hook_options", {})
                if options.get(self._host._plugin_id):
                    payload["options"] = options[self._host._plugin_id]
            return _require_handled(
                operation,
                self._host.call(operation, payload),
            )

        return dispatch

    def close(self) -> None:
        self._host.close()


class SubprocessResourceProviderAdapter:
    """Generic Contract 2 resource provider entrypoint."""

    def __init__(self, host: _SubprocessSessionHost) -> None:
        self._host = host

    def inventory(self, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        return _require_handled(
            "resource.inventory", self._host.call("resource.inventory", dict(payload or {}))
        )

    def action(self, payload: dict[str, Any]) -> dict[str, Any]:
        # ★ **不**判未处理：resource.action 是**按需**操作（用户点了才发），不是
        #   「声明了 resource_provider 就一定会发」的类型驱动操作。插件对不认识的
        #   action 返回 {"handled": False} 是**合法**的优雅路径 —— 实测 lumen-drift
        #   就是这么写的（resource.action 恒返回 handled:False）。
        return self._host.call("resource.action", dict(payload))

    def close(self) -> None:
        self._host.close()


class SubprocessViewAdapter:
    """Host-rendered declarative view backed by a Contract 2 subprocess."""

    def __init__(self, host: _SubprocessSessionHost) -> None:
        self._host = host

    def describe(self) -> dict[str, Any]:
        response = _require_handled("view.describe", self._host.call("view.describe", {}))
        descriptor = response.get("view", response)
        return validate_view_descriptor(descriptor)

    def action(self, action: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        # ★ **不**判未处理（与 resource.action 同理）：view.action 是**按需**操作，
        #   由用户在面板上点击触发。插件对不认识的 action 返回 {"handled": False}
        #   是合法优雅路径（实测 issue-wishlist / lumen-drift 都这么写），GUI 侧
        #   _dispatch 只在响应带 message 时弹提示，不会因此报错。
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
