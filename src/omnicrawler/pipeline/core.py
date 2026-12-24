from __future__ import annotations

import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..core.config import AppConfig
from ..core.errors import TaskStoppedError, WorkspaceCreateDeniedError
from ..core.native_sse_policy import native_sse_response_policy
from ..fetching.session import invalidate_cookie_sessions
from ..fetching.session_lease import session_lease
from ..quality.diagnostics import DiagnosticRecorder
from ..runtime.resources import ResourceGuard
from ..runtime.run_control import RunControl
from ..security.egress import EgressBroker
from ..security.policy import HostRateLimiter, RobotsPolicy, ScopePolicy
from ..services.metrics import RunMetrics
from ..services.record_sinks import RecordSinkManager, build_record_sink_manager
from ..services.regression_library import RegressionLibrary
from ..services.storage_backends import ObjectStore, build_object_store
from ..state import StateStore
from ..templates.template_monitor import TemplateMonitor
from ._builders import _PipelineBuilders
from ._exports import _PipelineExports
from ._extract import _PipelineExtract
from ._fetch import _PipelineFetch
from ._run import _PipelineRun
from .registry import build_registry

LOGGER = logging.getLogger("omnicrawler")


def _attach_audit_chain(state: Any, config: AppConfig) -> None:
    """按 ``audit.*`` 配置给 StateStore 挂上审计哈希链；失败不阻断采集。"""
    audit = config.section("audit")
    if not bool(audit.get("chain_enabled", True)):
        return
    attach = getattr(state, "attach_audit_chain", None)
    if attach is None:
        return
    try:
        from ..security.audit_chain import AuditChain

        chain_path = Path(str(audit.get("chain_path") or "logs/audit-chain.jsonl"))
        if not chain_path.is_absolute():
            chain_path = config.root / chain_path
        chain = AuditChain(
            chain_path,
            strict=bool(audit.get("strict_chain", False)),
        )
        attach(chain)
        LOGGER.debug("审计哈希链已挂载: %s", chain_path)
    except Exception as exc:  # noqa: BLE001 - 链不可用不阻断采集，但必须可见
        LOGGER.warning("审计哈希链不可用（采集继续，审计只写 SQLite）: %s", exc)



@dataclass(slots=True)
class PipelineDependencies:
    """Optional high-cost resources supplied by an application composition root.

    Injected resources remain owned by the caller unless ``close_injected`` is
    true.  Resources built by :class:`Pipeline` are always managed by it.  This
    keeps ``Pipeline(config)`` backward compatible while enabling lightweight
    tests and embedding without hidden database/storage construction.
    """

    egress: EgressBroker | None = None
    state: StateStore | None = None
    object_store: ObjectStore | None = None
    record_sinks: RecordSinkManager | None = None
    close_injected: bool = False


class Pipeline(_PipelineBuilders, _PipelineExports, _PipelineFetch, _PipelineRun, _PipelineExtract):
    """Nine-stage crawl orchestration engine with per-URL exception isolation.

    Stages: Setup, Fetch, Extract, Discover, PDF, Quality, Export, plus
    stream-mode and reprocess entry points.  Each stage is wrapped in
    try/except so a single URL failure never aborts the run; errors are
    classified as retryable or permanent, recorded in state, and surfaced
    via diagnostics and lifecycle hooks.  Checkpoints persisted after every
    stage allow ``resume=True`` to continue an interrupted run, and
    ``retry_failed=True`` to re-queue previously failed requests.
    """

    def __init__(
        self,
        config: AppConfig,
        *,
        dependencies: PipelineDependencies | None = None,
    ) -> None:
        """Initialize all pipeline subsystems from the given configuration.

        Args:
            config: Fully-resolved application configuration.
            dependencies: Optional externally constructed high-cost resources.
                Injected resources are not closed unless ``close_injected`` is
                explicitly enabled.

        Raises:
            Exception: 任一子系统构造失败时，已建资源全部释放后重新抛出。
        """
        from contextlib import ExitStack

        self.config = config
        self._native_sse_response_policy = native_sse_response_policy(config)
        # Direct Pipeline callers need the same opt-in gate as the config loader.
        if "startup_budget" in config.section("browser"):
            from ..fetching.browser_launch import require_owned_startup_budget

            require_owned_startup_budget(config)
        if self._native_sse_response_policy is not None and dependencies is not None and any(
            getattr(dependencies, key) is not None for key in ("egress", "state", "object_store", "record_sinks")
        ):
            raise ValueError("原生 SSE 响应流额度不接受注入组件")
        self.workspace = config.workspace
        try:
            self.workspace.mkdir(parents=True, exist_ok=True)
        except PermissionError as exc:
            raise WorkspaceCreateDeniedError() from exc
        self._close_stack = ExitStack()
        dependencies = dependencies or PipelineDependencies()

        def track(resource: Any) -> Any:
            self._close_stack.callback(self._try_close, resource)
            return resource

        try:
            self._close_stack.enter_context(session_lease(self.workspace))
            from ..core.request_budget_scope import task_body_limit, task_request_limit
            from ..state.task_request_head import require_unscoped_workspace
            from ._run import _comparison_scope
            from .ordered_sse import check_existing_subscription

            ordered = self._native_sse_response_policy and self._native_sse_response_policy.identity
            check_existing_subscription(config, _comparison_scope(config) if ordered else None)
            self._task_request_cap = task_request_limit(config)
            self._task_body_cap = task_body_limit(config, self._task_request_cap)
            if self._task_request_cap is None and not config.trial:
                require_unscoped_workspace(self.workspace / "state.sqlite3")
            if self._task_request_cap is not None and any(
                getattr(dependencies, name) is not None
                for name in ("egress", "state", "object_store", "record_sinks")
            ):
                raise ValueError("任务级请求额度不接受注入组件")
            invalidate_cookie_sessions(self.workspace)
            self.egress = (
                dependencies.egress
                if dependencies.egress is not None
                else EgressBroker(config)
            )
            self.registry = track(build_registry(config, self.egress, for_task=True))
            state_injected = dependencies.state is not None
            self._manage_state = not state_injected or dependencies.close_injected
            state = (
                dependencies.state
                if dependencies.state is not None
                else StateStore(
                    self.workspace / "state.sqlite3",
                    records_fts_enabled=config.section("storage").get("records_fts_enabled") is True,
                    working_records_enabled=(not config.trial
                                             and config.section("storage").get("working_records_enabled") is True),
                    write_batch_size=config.section("storage").get("records", {}).get("write_batch_size", "adaptive"),
                )
            )
            self.state = track(state) if self._manage_state else state
            # ---- A-P2-2：审计哈希链接线（2026-11-29）----
            #
            # 此前：``audit.chain_enabled``（默认 True）、``audit.strict_chain``、
            # ``audit.chain_path`` 三个配置项都在 ``config_defaults`` 里、
            # 也在 ``validate_config` 里做类型校验，但**代码从未实例化 AuditChain** ——
            # SQLite 的 chain_seq / prev_hash / record_hash 三列永远是 NULL，
            # ``logs/audit-chain.jsonl`` 从未生成。配置项存在但无效果，比缺这个功能更糟。
            #
            # 失败策略：链不可用 **不阻断采集**（与 ``strict_chain`` 无关 ——
            # 那个开关管的是「重放校验失败时 fail-closed」，不是「链建不起来要不要停」）。
            # 链建不起来时保持无链状态并显著告警，行为退回修前。
            _attach_audit_chain(self.state, config)
            self.registry.bind_plugin_runtime(config=config, state_store=self.state)
            object_store_injected = dependencies.object_store is not None
            object_store = (
                dependencies.object_store
                if dependencies.object_store is not None
                else build_object_store(config, self.egress)
            )
            self.object_store = (
                track(object_store)
                if not object_store_injected or dependencies.close_injected
                else object_store
            )
            sinks_injected = dependencies.record_sinks is not None
            self._manage_record_sinks = not sinks_injected or dependencies.close_injected
            self._local_page_resources = not (state_injected or object_store_injected or sinks_injected)
            sinks = (
                dependencies.record_sinks
                if dependencies.record_sinks is not None
                else build_record_sink_manager(config, self.egress)
            )
            self.record_sinks = track(sinks) if self._manage_record_sinks else sinks
            self.metrics = RunMetrics()
            self.source = self.registry.sources[config.source_kind](config)
            # Optional run-local visible-feature ranker. It shares state with the
            # source so discovery scores and after-observation rescoring agree.
            self.priority_learning = getattr(self.source, "priority_learning", None)
            self.scope = ScopePolicy(config)
            self.robots = RobotsPolicy(config, egress=self.egress)
            # ★ 2026-12-05（B2-5 接线）：把 robots 策略交给 source，让它能把
            #   `Sitemap:` 声明写进 `result.meta["robots_sitemaps"]`。
            #
            # ★ 为什么安全：`attach_robots` 在 `sources.py:65` 是**只读注入**
            #   （docstring 明写「由管线注入的 robots 策略（只读使用）」），
            #   而 `GenericSource.discover` 的保守实现**不新增任何 CrawlRequest**
            #   —— 只写 meta。守卫 `test_sitemaps_never_become_discovered_requests`
            #   钉住「注入前后发现结果逐条相同」。
            #
            # ★ `getattr` 兜底：插件型 source 不一定实现这个方法，缺它时
            #   行为与既有模板完全一致（`test_without_injection_nothing_changes`）。
            attach = getattr(self.source, "attach_robots", None)
            if callable(attach):
                attach(self.robots)
            self.limiter = HostRateLimiter(float(config.section("http").get("delay_seconds", 1)))
            self.diagnostics = DiagnosticRecorder(self.workspace, config.raw)
            self._local = threading.local()
            self._shared_fetchers: dict[str, Any] = {}
            self._shared_fetchers_lock = threading.Lock()
            # S2.5.45：线程局部 fetcher 注册表——close 时统一回收
            self._all_fetchers: list[Any] = []
            self._all_fetchers_lock = threading.Lock()
            self._processor_instances: dict[str, Any] = {}
            self._processor_lock = threading.Lock()  # S2.5.41：实例创建互斥
            # S4.5 P3#135：插件 hook_fail_open 只读一次，_emit 不再每事件重读配置
            self._hook_fail_open = bool(config.section("plugins").get("hook_fail_open", False))
            self._executor: ThreadPoolExecutor | None = None
            self._close_guard = threading.Lock()
            self._close_requested = False
            self._resources_closed = threading.Event()
            self.resource_guard = ResourceGuard(config)
            self._auth_provider = self._build_auth_provider()
            self._transformers = self._build_transformers()
            self.template_monitor = TemplateMonitor(config)
            self._api_discoveries: list[dict[str, Any]] = []
            self.run_control = RunControl(self.workspace)
            # ★ 2026-11-29：``tuning.run_control_poll_{min,max}_seconds``
            #   此前唯一的读者是 ``validate_config``（它在校验 min<=max），
            #   而真正的轮询间隔在 ``run_control.wait_if_paused`` 里硬编码 0.05/1.0。
            #   改配置不会有任何效果。这里把两个值真正传进去。
            _tuning = config.section("tuning")
            self.run_control.configure_poll_bounds(
                float(_tuning.get("run_control_poll_min_seconds", 0.05)),
                float(_tuning.get("run_control_poll_max_seconds", 1.0)),
            )
            self.regression_library = RegressionLibrary(config)
        except Exception:
            self._close_stack.close()  # S1.5.2：构造中途失败，回滚已建资源
            raise

    @staticmethod
    def _try_close(resource: Any) -> None:
        """单项关闭，失败不阻断其余资源回收。"""
        close = getattr(resource, "close", None)
        if callable(close):
            try:
                close()
            except Exception as exc:  # noqa: BLE001 - 关闭失败不应中断整体
                LOGGER.warning("关闭资源失败 %r: %s", resource, exc)

    def close(self) -> None:
        """Release shared fetchers, the thread pool, record sinks, and state."""
        with self._close_guard:
            if self._close_requested:
                return
            self._close_requested = True
            if self._drain_retired:
                # A thread blocked in a third-party read cannot be killed safely.
                # Keep *all* of its clients, state and the OS workspace lease
                # alive until it exits. Only this janitor can release that lease.
                threading.Thread(target=self._finish_deferred_close, name="omnicrawler-drain", daemon=True).start()
                return
        try:
            self._close_resources()
        finally:
            self._resources_closed.set()

    def _finish_deferred_close(self) -> None:
        try:
            self._close_resources()
        except Exception:
            LOGGER.exception("延后关闭旧管线资源失败")
        finally:
            self._resources_closed.set()

    def _close_resources(self) -> None:
        errors: list[Exception] = []
        # Drain active work before closing its clients/state or releasing the
        # session lease. Pending work is cancelled and remains resumable.
        if self._executor is not None:
            try:
                self._executor.shutdown(wait=True, cancel_futures=True)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
            self._executor = None
        # S2.5.45：线程局部 fetcher 也在 close 时统一回收（消除连接池泄漏）
        fetchers = list(self._shared_fetchers.values())
        with self._all_fetchers_lock:
            fetchers.extend(self._all_fetchers)
            self._all_fetchers.clear()
        for fetcher in fetchers:
            try:
                close = getattr(fetcher, "close", None)
                if callable(close):
                    close()
            except Exception as exc:  # noqa: BLE001 - 单项关闭隔离
                errors.append(exc)
        if self._manage_record_sinks:
            try:
                self.record_sinks.close()
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
        if self._manage_state:
            try:
                self.state.close()
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
        stack = getattr(self, "_close_stack", None)
        if stack is not None:
            try:
                stack.close()
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
        if errors:
            raise RuntimeError("Pipeline 关闭阶段存在异常: " + "; ".join(str(e) for e in errors)) from errors[0]

    def __enter__(self) -> Pipeline:
        return self

    def __exit__(self, *_args) -> None:
        self.close()

    def _get_executor(self, concurrency: int) -> ThreadPoolExecutor:
        """Return a reusable thread pool, creating it on first use."""
        if self._executor is None:
            self._executor = ThreadPoolExecutor(
                max_workers=concurrency, thread_name_prefix="omnicrawler"
            )
        return self._executor

    def _emit(self, event: str, **context: Any) -> list[Any]:
        if self._drain_retired and event in {"before_fetch", "after_fetch"}:
            # Late results cannot invoke business callbacks in a retired generation.
            raise TaskStoppedError("上一轮读取超过收尾时限；不再交付该请求的结果")
        return self.registry.emit(
            event,
            # Error observers may fail too: keep their exception in the registry
            # diagnostics, and let the original failure complete its normal cleanup.
            # All other event/callback failures retain their configured behavior.
            fail_open=self._hook_fail_open or (event == "on_error" and isinstance(context.get("error"), Exception)),
            pipeline=self,
            **context,
        )
