"""Playwright 浏览器池 —— 从 browser_fetcher.py 迁出（P1-3 第三批）。

含：
- ``_PoolTask``：单次抓取任务（request / done 事件 / 结果或异常 / discarded 标记）
- ``PlaywrightPool``：常驻 worker 线程池 + 上下文复用 + 跳转守卫 + 响应捕获

``_render`` 经 ``browser_engines.run_actions_for_page`` 执行动作序列（不反向依赖
BrowserFetcher）；``strip_cross_origin_credentials`` 来自 browser_guards。
"""
from __future__ import annotations

import json
import logging
import queue
import threading
import time
from collections import deque
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from fnmatch import fnmatch
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..core.browser_capture import api_capture_origins, capture_origin
from ..core.config import AppConfig
from ..core.errors import (
    BrowserNavigationIncompleteError,
    EgressBudgetExceededError,
    EgressDisabledError,
    ResponseTooLargeError,
    TaskQuotaExhaustedError,
    TaskStoppedError,
)
from ..core.models import CrawlRequest, FetchResult
from ..core.proxy_config import parse_proxy_endpoint
from ..core.safe_data import safe_json_loads
from ..core.utils import canonicalize_url, human_bytes
from ..security.egress import EgressBroker, _RuntimeExpiredError
from ..security.policy import NetworkTargetPolicy
from . import session_crypto, session_state
from .browser_data import collect_virtual_items, remaining_ms, render_deadline, render_stop
from .browser_engines import run_actions_for_page
from .browser_guards import strip_cross_origin_credentials
from .browser_launch import (
    launch_playwright_browser,
    require_owned_startup_budget,
    resolve_browser_runtime,
)
from .browser_trial import FieldRenderRequest, TrialResources

LOGGER = logging.getLogger(__name__)


def browser_read_only_navigation(config: AppConfig, request: CrawlRequest) -> bool:
    """Scope the transport deadline to ordinary GET navigation without actions."""
    return (not config.trial and not isinstance(request, FieldRenderRequest)
            and request.method == "GET" and not request.body
            and not config.section("browser").get("actions"))


@dataclass(slots=True)
class _PoolTask:
    request: CrawlRequest
    done: threading.Event
    result: FetchResult | None = None
    error: BaseException | None = None
    # S2.5.11：fetch 调用方超时后置位，worker 据此跳过渲染或释放 context
    discarded: threading.Event = field(default_factory=threading.Event)
    # Scheduled pool: FIFO age and session affinity are decided at enqueue time.
    enqueued_at: float = 0.0
    sticky_key: str = ""

class PlaywrightPool:
    """Thread-safe browser pool; each worker owns one browser and isolated reusable contexts."""

    def __init__(
        self,
        config: AppConfig,
        target_policy: NetworkTargetPolicy,
        size: int,
        egress: EgressBroker | None = None,
    ) -> None:
        self.config = config
        self._api_origins = api_capture_origins(config.section("browser").get("api_capture_origins", []))
        self.target_policy = target_policy
        self.egress = egress or EgressBroker(config, policy=target_policy)
        self.trial_resources: TrialResources | None = None
        if config.trial and (config.section("browser").get("persist_profile")
                             or config.section("browser").get("launch_args")
                             or config.section("session").get("persist_cookies")):
            raise PermissionError("浏览器试跑不允许持久会话或自定义启动参数")
        self._queues: list[queue.Queue[_PoolTask | None]] = [queue.Queue() for _ in range(size)]
        self._threads: list[threading.Thread] = []
        self._counter = 0
        self._lock = threading.Lock()
        self._closed = False
        for index, work_queue in enumerate(self._queues):
            thread = threading.Thread(
                target=self._worker,
                args=(work_queue,),
                name=f"omnicrawler-browser-{index}",
                daemon=True,
            )
            thread.start()
            self._threads.append(thread)

    @classmethod
    def fetch_with_owned_startup(
        cls, config: AppConfig, target_policy: NetworkTargetPolicy, egress: EgressBroker, request: CrawlRequest,
    ) -> FetchResult:
        """One browser for this fetch. No shared/warm worker or queue is touched."""
        deadline = egress.runtime_deadline
        url = urlsplit(request.url)
        if (
            not require_owned_startup_budget(config) or deadline is None
            or not browser_read_only_navigation(config, request) or request.body is not None or request.headers
            or request.meta.get("account") or request.meta.get("proxy")
            or url.scheme not in {"http", "https"} or not url.hostname or url.username is not None
        ):
            raise ValueError("该请求不符合单次 Playwright 启动预算的作用域")
        should_stop = render_stop(config.workspace)

        def remaining_ms() -> int:
            if should_stop():
                raise TaskStoppedError("任务已停止，禁止启动浏览器")
            # A prior outer grant may have been revoked while the SDK was starting.
            # This existing guard neither reserves nor charges a request slot.
            egress.require_request_headroom(request.url, purpose="browser")
            # Preserve the regular SDK maximum without allowing its zero (unlimited).
            remaining = int(min(30.0, deadline - time.monotonic()) * 1000)
            if remaining <= 0:
                raise TaskQuotaExhaustedError("网络运行时限不足以启动浏览器")
            return remaining

        def require_before_page() -> None:
            remaining_ms()

        remaining_ms()
        from playwright.sync_api import sync_playwright

        # This instance owns no workers. It only reuses the guarded render path.
        renderer = cls(config, target_policy, 0, egress)
        runtime = resolve_browser_runtime(config)
        remaining_ms()
        with sync_playwright() as playwright:
            browser = launch_playwright_browser(playwright, runtime, timeout_ms=remaining_ms())
            contexts: dict[str, Any] = {}
            retirement_confirmed = False
            try:
                remaining_ms()  # Never create a context from a late launcher result.
                result = renderer._render(browser, contexts, request, before_page=require_before_page)
            finally:
                for context in contexts.values():
                    with suppress(Exception):
                        context.close()
                try:
                    browser.close()
                except Exception as exc:
                    # No new browser under this task's unchanged broker after
                    # an unconfirmed owner. Preserve any original render error.
                    egress.disconnect_task()
                    LOGGER.warning("单次浏览器退出未确认，停止此任务出网 (%s)", type(exc).__name__)
                else:
                    retirement_confirmed = True
            if not retirement_confirmed:
                raise EgressDisabledError("单次浏览器退出未确认，未交付此页面")
            return result

    def _fetch_timeout(self) -> float:
        return float(self.config.section("http").get("timeout_seconds", 25)) + 30

    def fetch(self, request: CrawlRequest) -> FetchResult:
        task = _PoolTask(request, threading.Event())
        with self._lock:
            if self._closed:
                raise RuntimeError("Browser pool is closed")
            work_queue = self._queues[self._counter % len(self._queues)]
            self._counter += 1
            work_queue.put(task)  # 锁内入队，防止 close() 插入 None 哨兵
        timeout = self._fetch_timeout()
        if not task.done.wait(timeout):
            # S2.5.11：调用方超时——标记丢弃（worker 不再渲染/渲染后释放资源）
            task.discarded.set()
            raise TimeoutError(f"Browser pool worker did not finish within {timeout:g} seconds")
        if task.error is not None:
            raise task.error
        if task.result is None:
            raise RuntimeError("Browser pool returned no result")
        return task.result

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        for work_queue in self._queues:
            work_queue.put(None)
        for thread in self._threads:
            thread.join(timeout=10)

    def _worker(self, work_queue: queue.Queue) -> None:
        try:
            from playwright.sync_api import sync_playwright
            with sync_playwright() as playwright:
                browser_config = self.config.section("browser")
                # B03-006：Playwright 路径同样拒绝 launch_args 关闭 TLS 校验，
                # 并显式尊重 http.verify_tls（默认开启）。
                # 启动参数（含无头"保真"参数）统一由 browser_launch.build_launch_args 生成，
                # 不再与 Selenium 路径各存一份同样的规则。
                headless = bool(browser_config.get("headless", True))
                # 条目 5：channel 由 browser_launch 单一来源提供——不再打包
                # chromium_headless_shell，headless 必须靠它指向完整 Chromium。
                runtime_spec = resolve_browser_runtime(self.config, headless=headless)
                if runtime_spec.driver_kind != "playwright" and browser_config.get("selenium_fallback_engine") == "playwright":
                    # BrowserFetcher has already checked the explicit public-task
                    # fallback policy. Resolve the fallback driver deliberately.
                    fallback = "playwright" if runtime_spec.engine_family == "chromium" else "playwright-" + runtime_spec.engine_family
                    runtime_spec = resolve_browser_runtime(self.config, preferred_id=fallback, headless=headless)
                if not runtime_spec.verify_tls:
                    LOGGER.warning("Playwright 路径 verify_tls=false：TLS 校验已关闭（仅限受控内网站点）")
                # ★ 2026-11-29：这一段此前是 ``getattr(playwright, spec.engine_family,
                #   playwright.chromium).launch(**launch_kwargs(spec))`` 的**手写副本**，
                #   而 ``browser_launch.launch_playwright_browser`` 里写着一模一样的两行，
                #   **零调用者**（全仓 1 处引用 = 它自己的 def）。
                #
                #   两份「按 spec 拉起引擎」的实现并存，是典型的「改一处忘另一处」种子：
                #   将来给 ``launch_kwargs`` 加参数、或给某个引擎族加特殊处理，
                #   只有一份会被改。
                #
                #   合成一份：调用那个已有函数（它本来就是为这个用途写的）。
                browser = launch_playwright_browser(playwright, runtime_spec)
                contexts: dict[str, Any] = {}
                try:
                    while True:
                        task = work_queue.get()
                        if task is None:
                            return
                        self._handle_task(browser, contexts, task)
                finally:
                    for context in contexts.values():
                        try:
                            context.close()
                        except Exception as exc:
                            LOGGER.debug("Browser cleanup error: %s", exc)
                    browser.close()
        except Exception as startup_error:
            while True:
                task = work_queue.get()
                if task is None:
                    return
                task.error = startup_error
                task.done.set()

    def _handle_task(
        self, browser: Any, contexts: dict[str, Any], task: _PoolTask,
    ) -> None:
        """S2.5.11：单个任务的统一处理——丢弃检查、渲染、超时后资源释放。"""
        if task.discarded.is_set():
            task.error = TimeoutError("任务已被丢弃（调用方等待超时）")
            task.done.set()
            return
        isolated = isinstance(task.request, FieldRenderRequest)
        if isolated:
            contexts = {}  # Never share a task's live sessions or return this context to the pool.
        try:
            task.result = self._render(browser, contexts, task.request, should_stop=task.discarded.is_set)
        except BaseException as exc:
            task.error = exc
        finally:
            if task.discarded.is_set() or self.config.trial or isolated:
                # A timed-out page can still mutate a context even when rendering raised.
                context_key = self._context_key(task.request)
                context = contexts.pop(context_key, None)
                if context is not None:
                    try:
                        context.close()
                    except Exception as exc:
                        LOGGER.debug("Browser cleanup error: %s", exc)
            task.done.set()

    def _render(
        self, browser: Any, contexts: dict[str, Any], request: CrawlRequest, *,
        should_stop: Callable[[], bool] | None = None, before_page: Callable[[], None] | None = None,
    ) -> FetchResult:
        context_key = self._context_key(request)
        deadline = render_deadline(self.config.section("browser"), self._fetch_timeout())
        runtime_end = (self.egress.runtime_deadline
                       if browser_read_only_navigation(self.config, request) else None)
        runtime_is_first = runtime_end is not None and runtime_end <= deadline
        if runtime_end is not None and runtime_is_first:
            deadline = runtime_end

        def check_runtime() -> None:
            if runtime_end is not None and time.monotonic() >= runtime_end:
                raise TaskQuotaExhaustedError("网络运行时间预算已用尽")

        def navigation_remaining_ms() -> int:
            if not runtime_is_first:
                return remaining_ms(deadline)
            # A zero driver timeout means unlimited. Use one time snapshot
            # and refuse when no whole millisecond remains for navigation.
            remaining = int((deadline - time.monotonic()) * 1000)
            if remaining <= 0:
                raise TaskQuotaExhaustedError("网络运行时间预算已用尽")
            return remaining

        discarded = should_stop
        should_stop = render_stop(self.config.workspace, discarded)
        route_task_stopped = False

        def mark_route_task_stopped() -> None:
            nonlocal route_task_stopped
            route_task_stopped = True

        def require_route_owner() -> None:
            if route_task_stopped:
                raise TaskStoppedError("browser render cancelled")
            if discarded is not None and discarded():
                raise InterruptedError("browser render cancelled")
            check_runtime()

        def require_render_active() -> None:
            if route_task_stopped:
                raise TaskStoppedError("browser render cancelled")
            if should_stop():
                raise InterruptedError("browser render cancelled")

        for attempt in range(2):
            require_render_active()
            navigation_remaining_ms()
            context = contexts.get(context_key)
            if context is None:
                context = contexts[context_key] = self._new_context(browser, context_key, request)
            if before_page is not None:
                # An owned context can return after the lease expired or was revoked.
                before_page()
            page = context.new_page()
            api_candidates: list[dict[str, Any]] = []
            readiness_signal: list[dict[str, Any]] = []
            egress_budget_blocked = False
            concurrency_leases: dict[int, int] = {}
            concurrency_limit = getattr(self.egress, "maximum_concurrency", 0)
            concurrency_enabled = (
                not self.config.trial and not isinstance(request, FieldRenderRequest)
                and isinstance(concurrency_limit, int) and concurrency_limit > 0
            )

            redirecting: set[int] = set()
            main_frame = getattr(page, "main_frame", None)

            try:
                if isinstance(request, FieldRenderRequest):
                    page.route("**/*", lambda route: request.guard(route))
                else:
                    if concurrency_enabled:
                        page.on("response", partial(self._note_redirecting_response, redirecting=redirecting))
                        page.on("request", partial(
                            self._move_redirect_lease, leases=concurrency_leases, redirecting=redirecting,
                        ))
                        page.on("requestfinished", partial(
                            self._settle_concurrency_lease, leases=concurrency_leases, redirecting=redirecting,
                        ))
                        page.on("requestfailed", partial(self._settle_concurrency_lease, leases=concurrency_leases))

                    route_leases = concurrency_leases if concurrency_enabled else None

                    def observe_route(
                        route: Any, *, leases: dict[int, int] | None = route_leases, frame: Any = main_frame,
                    ) -> None:
                        nonlocal egress_budget_blocked
                        if self._guard_route(
                            route, target_url=request.url,
                            before_handoff=require_route_owner if discarded is not None or runtime_end is not None else None,
                            on_task_stop=mark_route_task_stopped,
                            concurrency_leases=leases,
                            main_frame=frame,
                        ):
                            egress_budget_blocked = True

                    page.route("**/*", observe_route)
                # A navigation response may arrive before Playwright commits the first URL.
                # Use the requested page (never the response itself) until that commit.
                def capture(
                    response: Any, current: Any = page, ac: list[dict[str, Any]] = api_candidates,
                    ready: list[dict[str, Any]] = readiness_signal,
                ) -> None:
                    if (route_task_stopped or (discarded is not None and discarded())
                            or (runtime_end is not None and time.monotonic() >= runtime_end)):
                        return
                    document_url = current.url
                    self._capture_response(
                        response, ac, document_url=request.url if document_url == "about:blank" else document_url,
                        readiness=ready,
                    )

                page.on("response", capture)
                started = time.monotonic()
                browser_config = self.config.section("browser")
                wait_until = str(browser_config.get("wait_until", "networkidle"))
                navigation_timed_out = False
                browser_timeout = navigation_remaining_ms()
                http_timeout = int(float(self.config.section("http").get("timeout_seconds", 25)) * 1000)
                if runtime_end is not None and http_timeout == 0:
                    # Playwright interprets zero as unlimited; keep the active
                    # deadline instead without changing uncapped navigation.
                    http_timeout = browser_timeout
                runtime_capped_navigation = runtime_is_first and browser_timeout <= http_timeout
                try:
                    response = page.goto(
                        request.url, wait_until=wait_until, timeout=min(browser_timeout, http_timeout),
                    )
                except Exception as exc:  # noqa: BLE001 —— 只吞「等待条件超时」，其余原样抛出
                    # wait_until 超时**不等于**导航失败：页面通常已加载完，只是
                    # networkidle 永不静默（轮询 / 埋点 / 长连接）。旧实现把这种超时
                    # 当抓取失败 → 整页 0 条记录（实测 scrapethissite 国家列表：
                    # Page.goto: Timeout 25000ms exceeded, waiting until "networkidle"）。
                    # 仅超时类异常降级为"用已加载的 DOM 继续"；DNS / 证书 / 被拦截等
                    # 真实失败照旧上抛，不掩盖。
                    try:
                        require_render_active()
                    except (TaskStoppedError, InterruptedError) as cancelled:
                        raise cancelled from exc
                    if "timeout" not in type(exc).__name__.lower():
                        if egress_budget_blocked:
                            check_runtime()
                        raise
                    check_runtime()
                    if runtime_capped_navigation:
                        # Playwright's millisecond timeout is rounded down, so
                        # the callback may return just before the absolute stop.
                        raise TaskQuotaExhaustedError("网络运行时间预算已用尽") from exc
                    # 只有浏览器已经提交到一个 HTTP(S) 文档，才能使用当前 DOM。
                    # about:blank / chrome-error:// 等表示导航尚未成功，必须保留原超时。
                    if canonicalize_url(request.url, str(page.url)) is None:
                        raise
                    if (runtime_end is not None and self.config.source_kind == "browser" and wait_until == "load"
                            and "plugin_batch" not in self.config.section("extract")):
                        # The earlier navigation timeout is not the task clock expiring,
                        # but this bounded task explicitly required a complete load.
                        # Keep this page pending instead of treating the partial DOM as a deliverable.
                        raise BrowserNavigationIncompleteError("浏览器在导航时限内未完成 load，部分 DOM 未交付") from exc
                    navigation_timed_out = True
                    LOGGER.warning(
                        "等待条件超时，改用已加载 DOM 继续: %s (wait_until=%s)",
                        request.url, wait_until,
                    )
                    response = None
                # goto() reports the final navigation after HTTP redirects. Do
                # not run successful-page actions or wait for selectors on a
                # known error document: that would hide its status under a
                # timeout and trigger an unrelated renderer retry. Keep the
                # bounded DOM for explicit authentication and diagnostics.
                require_render_active()
                if response is not None and 400 <= response.status <= 599:
                    browser_config = {}
                readiness = run_actions_for_page(
                    page, browser_config.get("actions", []), trace=request.meta.get("_browser_action_trace"),
                    attempt=attempt + 1, readiness=browser_config.get("readiness", {}), responses=readiness_signal,
                    should_stop=should_stop, deadline=deadline,
                ) or {}
                collection = browser_config.get("collection", {})
                collection_status = readiness if readiness.get("completeness") == "partial" else {}
                if collection:
                    if collection.get("item_selector") != self.config.section("extract").get("item_selector"):
                        raise ValueError("browser collection item_selector must equal extract.item_selector")
                    html, collection_status = collect_virtual_items(
                        page.evaluate, collection,
                        maximum_bytes=int(self.config.section("http").get("max_response_bytes", 50_000_000)),
                        should_stop=should_stop, deadline=deadline,
                    )
                    body = html.encode("utf-8")
                else:
                    body = page.content().encode("utf-8")
                final_url = page.url
                self.egress.authorize(final_url, purpose="browser", count_request=False)
                maximum = int(self.config.section("http").get("max_response_bytes", 50_000_000))
                if len(body) > maximum:
                    raise ResponseTooLargeError(f"浏览器页面超过大小限制: {human_bytes(len(body))} > {human_bytes(maximum)}")
                require_render_active()
                navigation_remaining_ms()
                if not self.config.trial and not isinstance(request, FieldRenderRequest):
                    self.egress.record_response(len(body), url=final_url)
                    self._save_context(context, context_key)
                # An action or redirect may have replaced the document. Freeze only evidence
                # belonging to its final origin (or an explicitly declared API origin).
                captured = [item for item in api_candidates if self._capture_allowed(item["url"], final_url)]
                headers = {
                    "content-type": "text/html; charset=utf-8",
                    "x-omnicrawler-navigation-status": (
                        "timeout-dom-recovered" if navigation_timed_out else "complete"
                    ),
                    "x-omnicrawler-api-candidates": json.dumps(
                        [
                            {key: value for key, value in item.items() if key not in {"json", "text"}}
                            for item in captured[:100]
                        ],
                        ensure_ascii=False,
                    ),
                }
                return FetchResult(
                    request,
                    final_url,
                    # goto 超时没有 HTTP Response，不能伪造 200；0 明确表示状态未知，
                    # DOM 可用性与降级原因由 header/meta 单独陈述。
                    response.status if response else 0,
                    headers,
                    body,
                    time.monotonic() - started,
                    {
                        "api_responses": captured,
                        "navigation_timed_out": navigation_timed_out,
                        "data_readiness": readiness,
                        "collection": collection_status,
                        **({"browser_egress_budget_blocked": True} if egress_budget_blocked else {}),
                    },
                )
            except (BrowserNavigationIncompleteError, TaskQuotaExhaustedError, TaskStoppedError, InterruptedError):
                raise
            except _RuntimeExpiredError as exc:
                if runtime_end is not None:
                    raise TaskQuotaExhaustedError(str(exc)) from exc
                raise
            except Exception as exc:
                try:
                    require_render_active()
                except (TaskStoppedError, InterruptedError) as cancelled:
                    raise cancelled from exc
                if isinstance(exc, TimeoutError) and runtime_is_first:
                    navigation_remaining_ms()
                if (attempt == 0 and not self.config.trial and not isinstance(request, FieldRenderRequest)
                        and deadline - time.monotonic() >= 0.001 and not should_stop()):
                    LOGGER.warning("浏览器渲染第 1 次尝试失败: %s", exc)
                    try:
                        context.close()
                    except Exception as exc:
                        LOGGER.debug("Browser cleanup error: %s", exc)
                    contexts.pop(context_key, None)
                    continue
                raise
            finally:
                try:
                    page.close()
                except Exception as exc:
                    LOGGER.debug("Browser cleanup error: %s", exc)
                finally:
                    for lease_key in list(concurrency_leases):
                        token = concurrency_leases.pop(lease_key, None)
                        if token is not None:
                            self.egress.release_concurrency_slot(token)
        raise RuntimeError("Unreachable browser retry state")

    def _context_key(self, request: CrawlRequest) -> str:
        # U1：会话身份键的推导收口到 session_state（登录会话页与爬取共用同一真源）。
        return session_state.context_key_for_request(self.config, request)

    def _state_path(self, context_key: str) -> Path | None:
        if self.config.trial:
            return None
        # U1：路径规则收口到 session_state —— 此前是本类私有的两行内联规则，
        # 登录会话管理器若各写一份必然漂移（登录保存的会话与爬取复用的会话
        # 指向两个文件 ⇒ 登录了也白登录）。
        return session_state.session_state_path(self.config, context_key)

    def _presentation_fixes_enabled(self) -> bool:
        """读取 browser.stealth_level —— **只控制呈现层修正**，不控制任何指纹伪造。

        语义（2026-12-05 收敛）：这个开关的全部作用是「让无头浏览器在页面上
        呈现为正常有头浏览器」，即注入 vendored 的 `stealth.min.js` 与
        `navigator.webdriver` 覆盖。它**不**生成随机指纹、不改 Canvas/WebGL/
        Audio、不伪造 navigator.plugins、不覆盖时区/平台/语言、不做行为模拟。

        `off`（默认）= 不注入任何脚本；`low` / `medium` / `high` = 同一套
        呈现层修正（三个值等价，保留是为了不破坏既有配置文件）。默认值从
        `low` 改为 `off`：注入脚本会让「我们是什么」这件事对用户不透明，
        显式开启才是知情同意。

        validate_config 已把非法值判为 error；这里对**运行期**直接构造的
        配置对象再防御一次：未知值按 off（不注入）并告警，不静默注入。
        """
        raw = str(self.config.section("browser").get("stealth_level", "off")).strip().lower()
        if raw == "off":
            return False
        if raw in {"low", "medium", "high"}:
            return True
        LOGGER.warning(
            "browser.stealth_level=%r 非法（允许 off/low/medium/high），按 off 处理（不注入）", raw
        )
        return False

    def _new_context(self, browser: Any, context_key: str, request: CrawlRequest) -> Any:
        offline = self.config.trial or isinstance(request, FieldRenderRequest)
        state_path = None if offline else self._state_path(context_key)
        options: dict[str, Any] = {"user_agent": self.config.section("http").get("user_agent"), "service_workers": "block"}
        if offline:
            options.update(offline=True, accept_downloads=False)
        viewport = self.config.section("browser").get("viewport")
        if viewport is not None:
            if not isinstance(viewport, dict) or set(viewport) != {"width", "height"}:
                raise ValueError("browser.viewport must contain width and height")
            if any(type(value) is not int or not 1 <= value <= 16384 for value in viewport.values()):
                raise ValueError("browser.viewport dimensions must be integers in 1..16384")
            options["viewport"] = dict(viewport)
        if state_path and state_path.is_file():
            # U5（§11.8）：快照读取统一走 session_crypto —— 信封解密 / 旧明文一次性迁移；
            # 解密后的 dict 直接传 Playwright，**绝不落临时明文文件**。
            options["storage_state"] = session_crypto.load_storage_state(state_path)
        # S2.5.13：与 _context_key 同源——meta 代理优先，否则配置代理
        # FINAL-S9：代理统一过 NetworkTargetPolicy——与 http/async 引擎既有
        # 行为一致（二者自始即校验配置代理），浏览器路径此前是唯一未校验的旁路。
        # 注意：本地网关代理（如 127.0.0.1:7890）属私网目标，默认被拒——
        # 需要时在 http 段显式开启 allow_private_network: true（三引擎通用开关）。
        proxy = str(request.meta.get("proxy") or self.config.section("http").get("proxy") or "")
        if proxy:
            endpoint = parse_proxy_endpoint(proxy)
            self.target_policy.require(endpoint.server)
            options["proxy"] = endpoint.browser_options()
        context = browser.new_context(**options)
        if offline:
            # The page route below handles permitted reads. Anything else (e.g.
            # a popup's very first request) has only a deny-all context route.
            try:
                context.route("**/*", lambda route: route.abort("blockedbyclient"))
                # A handled socket has no upstream until connect_to_server().
                # Calling sync close() here can deadlock the dispatch loop.
                context.route_web_socket("**/*", lambda _socket: None)
                context.add_init_script(
                    "Object.defineProperty(globalThis,'WebSocket',{value:class WebSocket {"
                    "constructor(){throw new DOMException('Read-only trial','SecurityError')}}});"
                )
            except Exception as exc:
                context.close()
                raise PermissionError("当前驱动不能限制试跑的浏览器出网") from exc
        # -- 呈现层修正（2026-12-05 收敛）：只让无头浏览器呈现为正常有头浏览器 --
        # 注入 vendored stealth.min.js（puppeteer-extra extract-stealth-evasions，MIT）
        # 与 navigator.webdriver 覆盖。**不做**指纹伪造：没有 Canvas/WebGL/Audio 噪声、
        # 没有 navigator.plugins 伪造、没有时区/平台/语言/硬件覆盖、没有行为模拟。
        # ★ UA 恒取 http.user_agent：诚实自报铁则不因这个开关放宽。
        # 关掉它（browser.stealth_level: off，默认）则一条脚本都不注入。
        if self._presentation_fixes_enabled():
            stealth_path = Path(__file__).resolve().parent / "stealth.min.js"
            if stealth_path.is_file():
                try:
                    context.add_init_script(path=str(stealth_path))
                except Exception as exc:
                    LOGGER.warning("Presentation script injection failed: %s", exc)
            try:
                context.add_init_script(
                    "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
                )
            except Exception as exc:
                LOGGER.warning("Presentation script injection failed: %s", exc)
        extra_headers = {
            **self.config.section("http").get("headers", {}),
            **self.config.section("source").get("headers", {}),
            **request.headers,
        }
        if extra_headers:
            context.set_extra_http_headers({str(key): str(value) for key, value in extra_headers.items()})
        return context

    def _save_context(self, context: Any, context_key: str) -> None:
        state_path = self._state_path(context_key)
        if state_path is None:
            return
        state_path.parent.mkdir(parents=True, exist_ok=True)
        # U5（§11.8）：storage_state() 取 dict → 信封原子写（0600）。明文不落盘。
        session_crypto.save_storage_state(context.storage_state(), state_path)

    def _note_redirecting_response(self, response: Any, *, redirecting: set[int]) -> None:
        """Remember a redirect response until its successor request takes over the lease."""
        try:
            status = getattr(response, "status", 0)
            headers = getattr(response, "headers", None)
            location = headers.get("location") if isinstance(headers, dict) else None
            if status in {301, 302, 303, 307, 308} and location:
                request = getattr(response, "request", None)
                if request is not None:
                    redirecting.add(id(request))
        except Exception:  # noqa: BLE001 — a malformed driver event must not decide custody
            return

    def _move_redirect_lease(
        self, lease_request: Any, *, leases: dict[int, int], redirecting: set[int],
    ) -> None:
        """Move a child lease to the redirect target Playwright does not route again."""
        predecessor = getattr(lease_request, "redirected_from", None)
        if predecessor is None:
            return
        predecessor_key = id(predecessor)
        redirecting.discard(predecessor_key)
        token = leases.pop(predecessor_key, None)
        if token is None:
            return
        target_key = id(lease_request)
        if target_key in leases:
            self.egress.release_concurrency_slot(token)
        else:
            leases[target_key] = token

    def _settle_concurrency_lease(
        self, lease_request: Any, *, leases: dict[int, int], redirecting: set[int] | None = None,
    ) -> None:
        """Hold a lease across redirects, releasing it only when the final request settles."""
        key = id(lease_request)
        if redirecting is not None and key in redirecting:
            return
        token = leases.pop(key, None)
        if token is None:
            return
        redirected = getattr(lease_request, "redirected_to", None)
        if redirected is not None:
            target_key = id(redirected)
            if target_key not in leases:
                leases[target_key] = token
                return
        self.egress.release_concurrency_slot(token)

    @staticmethod
    def _is_main_navigation_chain(request: Any, target_url: str, main_frame: Any = None) -> bool:
        """The outer request() holds one seat for the main frame's top-level navigation chain."""
        if main_frame is not None:
            if getattr(request, "resource_type", None) != "document":
                return False
            frame = getattr(request, "frame", None)
            return frame is not None and frame == main_frame
        # Fallback only for host test doubles without Playwright frame identity.
        if getattr(request, "resource_type", None) != "document":
            return False
        return (getattr(request, "url", None) == target_url
                or getattr(request, "redirected_from", None) is not None)

    def _guard_route(
        self, route: Any, *, target_url: str = "",
        before_handoff: Callable[[], None] | None = None,
        on_task_stop: Callable[[], None] | None = None,
        concurrency_leases: dict[int, int] | None = None,
        main_frame: Any = None,
    ) -> bool:
        """Return whether the online route was refused by the egress budget."""
        if self.config.trial:
            try:
                if route.request.method not in {"GET", "HEAD"} or self.trial_resources is None:
                    raise PermissionError("试跑拒绝写入或未授权请求")
                self.trial_resources.fulfill(route, target_url)
            except Exception as exc:
                if isinstance(exc, EgressBudgetExceededError):
                    self.egress.disconnect_task()
                LOGGER.debug("试跑浏览器请求未放行 (%s)", type(exc).__name__)
                route.abort("blockedbyclient")
            return False
        routed_request = getattr(route, "request", None)
        request_key = id(routed_request)
        lease_held = False
        lease_required = (
            concurrency_leases is not None and routed_request is not None
            and not self._is_main_navigation_chain(routed_request, target_url, main_frame)
        )

        def release_route_lease() -> None:
            nonlocal lease_held
            if lease_held and concurrency_leases is not None:
                token = concurrency_leases.pop(request_key, None)
                if token is not None:
                    self.egress.release_concurrency_slot(token)
            lease_held = False

        def handoff() -> None:
            nonlocal lease_held
            if before_handoff is not None:
                before_handoff()
            if lease_required:
                assert concurrency_leases is not None
                if concurrency_leases.get(request_key) is not None:
                    return
                token = self.egress.acquire_concurrency_slot(
                    str(getattr(routed_request, "url", "")), purpose="browser"
                )
                concurrency_leases[request_key] = token
                lease_held = True

        try:
            if before_handoff is not None:
                before_handoff()
            headers = getattr(route.request, "headers", {}) or {}
            headers = headers if isinstance(headers, dict) else {}
            egress = getattr(self, "egress", None)
            if egress is None:
                self.target_policy.require(route.request.url)
                handoff()
            else:
                egress.authorize(
                    route.request.url,
                    purpose="browser",
                    headers=headers,
                    _before_handoff=handoff,
                )
            # S1.3.4：跨来源（CDN/三方脚本/分析）请求剥除认证凭据头。
            stripped = strip_cross_origin_credentials(headers, target_url, route.request.url)
            if before_handoff is not None:
                # Past the broker handoff, never refund on a late cancellation.
                before_handoff()
        except EgressBudgetExceededError:
            release_route_lease()
            route.abort("blockedbyclient")
            return True
        except TaskStoppedError:
            release_route_lease()
            if on_task_stop is not None:
                on_task_stop()
            route.abort("blockedbyclient")
        except (PermissionError, InterruptedError, RuntimeError):
            release_route_lease()
            route.abort("blockedbyclient")
        else:
            # Do not catch SDK dispatch failures as an unsent refusal:
            # continuation may have taken effect before reporting an error.
            try:
                if stripped is None:
                    route.continue_()
                else:
                    route.continue_(headers=stripped)
            except BaseException:
                release_route_lease()
                raise
        return False

    def _capture_allowed(self, url: str, document_url: str) -> bool:
        origin = capture_origin(url)
        return origin is not None and (origin == capture_origin(document_url) or origin in self._api_origins)

    def _capture_response(
        self, response: Any, output: list[dict[str, Any]], *, document_url: str,
        readiness: list[dict[str, Any]] | None = None,
    ) -> None:
        try:
            browser = self.config.section("browser")
            # wait_for_data tests any matching 2xx response. Retain only that first
            # transient signal, without authorizing headers, payloads or discovery.
            if readiness is not None and not readiness:
                pattern = (browser.get("readiness") or {}).get("response_url")
                if pattern and fnmatch(response.url, str(pattern)) and 200 <= response.status < 300:
                    if response.request.resource_type in {"xhr", "fetch"} or (
                        "json" in (response.header_value("content-type") or "")
                    ):
                        readiness.append({"url": response.url, "status": response.status})
            if not self._capture_allowed(response.url, document_url):
                return
            resource_type = response.request.resource_type
            content_type = response.headers.get("content-type", "")
            if resource_type in {"xhr", "fetch"} or "json" in content_type:
                entry: dict[str, Any] = {
                    "url": response.url,
                    "method": response.request.method,
                    "status": response.status,
                    "resource_type": resource_type,
                    "content_type": content_type,
                }
                request_headers = getattr(response.request, "headers", {}) or {}
                if isinstance(request_headers, dict):
                    safe_names = {"accept", "content-type", "x-requested-with", "origin", "referer"}
                    entry["request_headers"] = {
                        str(key): str(value) for key, value in request_headers.items()
                        if str(key).casefold() in safe_names
                    }
                if response.request.method.upper() not in {"GET", "HEAD"}:
                    try:
                        post_data = response.request.post_data
                        if post_data:
                            try:
                                entry["request_payload"] = json.loads(post_data)
                            except (TypeError, json.JSONDecodeError):
                                entry["request_payload"] = post_data
                    except Exception as exc:
                        LOGGER.info("Evidence capture failed, skipping: %s", exc)
                if browser.get("capture_api_responses", True):
                    per_response = max(0, int(browser.get("max_api_response_bytes", 1_000_000)))
                    total_limit = max(0, int(browser.get("max_api_capture_bytes", 10_000_000)))
                    captured = sum(int(item.get("captured_bytes", 0)) for item in output)
                    declared = response.headers.get("content-length", "")
                    # 已知 Content-Length 超限时不提取应用副本。
                    # 正文在捕获限额内实际提取后才记账；不是线路流量预留。
                    declared_len = int(declared) if declared.isdigit() else -1
                    if (
                        (declared_len > per_response and declared_len != -1)
                        or captured + (declared_len if declared_len != -1 else 0) > total_limit
                    ):
                        entry["capture_skipped"] = "size_limit"
                    else:
                        body = response.body()
                        if len(body) <= per_response and captured + len(body) <= total_limit:
                            egress = getattr(self, "egress", None)
                            if egress is not None and not self.config.trial:
                                egress.record_response(len(body), url=response.url)
                            entry["captured_bytes"] = len(body)
                            text = body.decode("utf-8", errors="replace")
                            if "json" in content_type:
                                parsed = safe_json_loads(text)
                                if parsed is not None:
                                    entry["json"] = parsed
                                else:
                                    entry["text"] = text
                            else:
                                entry["text"] = text
                        else:
                            entry["capture_skipped"] = "size_limit"
                output.append(entry)
        except EgressBudgetExceededError:
            egress = getattr(self, "egress", None)
            if egress is not None:
                egress.disconnect_task()
        except Exception as exc:
            LOGGER.info("Evidence capture failed, skipping: %s", exc)



@dataclass(slots=True)
class _ScheduledWorker:
    index: int
    queue: deque[_PoolTask] = field(default_factory=deque)
    ready: bool = True
    alive: bool = True
    context_keys: set[str] = field(default_factory=set)
    tasks_done: int = 0


class ScheduledPlaywrightPool(PlaywrightPool):
    """Lazy browser workers with FIFO queue-age dispatch and session affinity."""

    def __init__(
        self,
        config: AppConfig,
        target_policy: NetworkTargetPolicy,
        size: int,
        egress: EgressBroker | None = None,
    ) -> None:
        self.config = config
        self._api_origins = api_capture_origins(config.section("browser").get("api_capture_origins", []))
        self.target_policy = target_policy
        self.egress = egress or EgressBroker(config, policy=target_policy)
        self.trial_resources: TrialResources | None = None
        if config.trial and (config.section("browser").get("persist_profile")
                             or config.section("browser").get("launch_args")
                             or config.section("session").get("persist_cookies")):
            raise PermissionError("浏览器试跑不允许持久会话或自定义启动参数")
        self._size = max(1, int(size))
        self._condition = threading.Condition()
        self._closed = False
        self._next_index = 0
        self._workers: dict[int, _ScheduledWorker] = {}
        self._waiting: deque[_PoolTask] = deque()
        self._sticky: dict[str, int] = {}
        self._threads: list[threading.Thread] = []
        self._playwright_factory: Callable[[], Any] | None = None
        browser = config.section("browser")
        self._idle_seconds = max(0, int(browser.get("pool_idle_seconds", 0) or 0))
        self._max_tasks = max(0, int(browser.get("pool_max_tasks", 0) or 0))
        self._max_rss_mb = max(0, int(browser.get("pool_max_rss_mb", 0) or 0))
        self._stats: dict[str, Any] = {
            "workers_started": 0, "browsers_started": 0, "tasks_dispatched": 0,
            "tasks_completed": 0, "tasks_discarded": 0, "browser_restarts": 0,
            "idle_retired": 0, "memory_retired": 0, "task_retired": 0,
            "queue_wait_ms_total": 0.0, "queue_wait_max_ms": 0.0,
        }

    def stats(self) -> dict[str, Any]:
        with self._condition:
            result = dict(self._stats)
            dispatched = max(1, int(result["tasks_dispatched"]))
            result["queue_wait_avg_ms"] = round(result["queue_wait_ms_total"] / dispatched, 3)
            result["workers_live"] = len(self._workers)
            result["waiting_tasks"] = len(self._waiting)
            result["idle_workers"] = sum(worker.ready for worker in self._workers.values())
            return result

    def _drop_sticky_locked(self, index: int) -> None:
        for key in [key for key, owner in self._sticky.items() if owner == index]:
            self._sticky.pop(key, None)
            worker = self._workers.get(index)
            if worker is not None:
                worker.context_keys.discard(key)

    def _remove_worker_locked(self, index: int) -> None:
        state = self._workers.pop(index, None)
        if state is not None:
            state.alive = False
            for task in state.queue:
                if not task.discarded.is_set():
                    self._waiting.append(task)
            state.queue.clear()
        self._drop_sticky_locked(index)
        if not self._closed and self._waiting and len(self._workers) < self._size:
            self._spawn_locked()
        self._condition.notify_all()

    def _bind_locked(self, key: str, index: int) -> None:
        if not key:
            return
        previous = self._sticky.get(key)
        if previous == index:
            worker = self._workers.get(index)
            if worker is not None:
                worker.context_keys.add(key)
            return
        if previous is not None:
            prior = self._workers.get(previous)
            if prior is not None:
                prior.context_keys.discard(key)
        self._sticky[key] = index
        worker = self._workers.get(index)
        if worker is not None:
            worker.context_keys.add(key)

    def _spawn_locked(self) -> _ScheduledWorker:
        index = self._next_index
        self._next_index += 1
        worker = _ScheduledWorker(index)
        self._workers[index] = worker
        thread = threading.Thread(
            target=self._scheduled_worker, args=(index,),
            name=f"omnicrawler-browser-scheduled-{index}", daemon=True,
        )
        self._threads.append(thread)
        self._stats["workers_started"] += 1
        thread.start()
        return worker

    @staticmethod
    def _idle_worker_locked(workers: dict[int, _ScheduledWorker]) -> _ScheduledWorker | None:
        for worker in workers.values():
            if worker.alive and worker.ready and not worker.queue:
                return worker
        return None

    def _enqueue_locked(self, task: _PoolTask, key: str) -> None:
        task.sticky_key = key
        owner = self._sticky.get(key) if key else None
        if owner is not None:
            worker = self._workers.get(owner)
            if worker is not None and worker.alive:
                worker.queue.append(task)
                worker.ready = False
                return
            self._drop_sticky_locked(owner)
        idle = self._idle_worker_locked(self._workers)
        if idle is not None:
            idle.ready = False
            idle.queue.append(task)
            self._bind_locked(key, idle.index)
            return
        if len(self._workers) < self._size:
            worker = self._spawn_locked()
            worker.ready = False
            worker.queue.append(task)
            self._bind_locked(key, worker.index)
            return
        self._waiting.append(task)

    def fetch(self, request: CrawlRequest) -> FetchResult:
        task = _PoolTask(request, threading.Event())
        task.enqueued_at = time.monotonic()
        key = self._context_key(request)
        with self._condition:
            if self._closed:
                raise RuntimeError("Browser pool is closed")
            self._enqueue_locked(task, key)
            self._condition.notify_all()
        timeout = self._fetch_timeout()
        if not task.done.wait(timeout):
            task.discarded.set()
            raise TimeoutError(f"Browser pool worker did not finish within {timeout:g} seconds")
        if task.error is not None:
            raise task.error
        if task.result is None:
            raise RuntimeError("Browser pool returned no result")
        return task.result

    def _pop_task_locked(self, worker: _ScheduledWorker) -> _PoolTask | None:
        task = worker.queue.popleft() if worker.queue else None
        if task is None:
            for position, candidate in enumerate(self._waiting):
                key = candidate.sticky_key
                owner = self._sticky.get(key) if key else None
                if owner is None or owner == worker.index:
                    task = candidate
                    del self._waiting[position]
                    break
            else:
                return None
        worker.ready = False
        if task.sticky_key:
            self._bind_locked(task.sticky_key, worker.index)
        self._stats["tasks_dispatched"] += 1
        if task.enqueued_at:
            waited = max(0.0, (time.monotonic() - task.enqueued_at) * 1000.0)
            self._stats["queue_wait_ms_total"] += waited
            self._stats["queue_wait_max_ms"] = max(self._stats["queue_wait_max_ms"], waited)
        return task

    def _wait_for_task(self, index: int) -> _PoolTask | None:
        with self._condition:
            worker = self._workers.get(index)
            if worker is None:
                return None
            idle_since: float | None = None
            while True:
                task = self._pop_task_locked(worker)
                if task is not None:
                    return task
                if self._closed:
                    return None
                worker.ready = True
                timeout: float | None = None
                if self._idle_seconds > 0:
                    if idle_since is None:
                        idle_since = time.monotonic()
                    remaining = self._idle_seconds - (time.monotonic() - idle_since)
                    if remaining <= 0:
                        self._remove_worker_locked(index)
                        self._stats["idle_retired"] += 1
                        return None
                    timeout = remaining
                notified = self._condition.wait(timeout)
                if self._closed:
                    return None
                if notified:
                    idle_since = None

    @staticmethod
    def _browser_alive(browser: Any) -> bool:
        checker = getattr(browser, "is_connected", None)
        if checker is None:
            return True
        try:
            return bool(checker())
        except Exception:
            return False

    def _launch_scheduled_browser(self, playwright: Any) -> Any:
        browser_config = self.config.section("browser")
        headless = bool(browser_config.get("headless", True))
        runtime_spec = resolve_browser_runtime(self.config, headless=headless)
        if runtime_spec.driver_kind != "playwright" and browser_config.get("selenium_fallback_engine") == "playwright":
            fallback = "playwright" if runtime_spec.engine_family == "chromium" else "playwright-" + runtime_spec.engine_family
            runtime_spec = resolve_browser_runtime(self.config, preferred_id=fallback, headless=headless)
        if not runtime_spec.verify_tls:
            LOGGER.warning("Playwright 路径 verify_tls=false：TLS 校验已关闭（仅限受控内网站点）")
        return launch_playwright_browser(playwright, runtime_spec)

    def _process_rss_bytes(self) -> int:
        try:
            import psutil
            process = psutil.Process()
            total = process.memory_info().rss
            for child in process.children(recursive=True):
                with suppress(Exception):
                    total += child.memory_info().rss
            return total
        except Exception:
            return 0

    def _retire_reason(self, index: int) -> str:
        with self._condition:
            worker = self._workers.get(index)
            if worker is None or self._closed:
                return "closed"
            if self._max_tasks > 0 and worker.tasks_done >= self._max_tasks:
                return "task"
        if self._max_rss_mb > 0 and self._process_rss_bytes() > self._max_rss_mb * 1024 * 1024:
            return "memory"
        return ""

    def _scheduled_worker(self, index: int) -> None:
        factory = self._playwright_factory
        if factory is None:
            from playwright.sync_api import sync_playwright
            factory = sync_playwright
        playwright_cm = None
        playwright = None
        browser = None
        contexts: dict[str, Any] = {}
        try:
            playwright_cm = factory()
            playwright = playwright_cm.__enter__()
            while True:
                task = self._wait_for_task(index)
                if task is None:
                    break
                try:
                    attempt = 0
                    while True:
                        if browser is None or not self._browser_alive(browser):
                            if browser is not None:
                                for context in contexts.values():
                                    with suppress(Exception):
                                        context.close()
                                contexts.clear()
                                with suppress(Exception):
                                    browser.close()
                            browser = self._launch_scheduled_browser(playwright)
                            with self._condition:
                                self._stats["browsers_started"] += 1
                                if self._stats["browsers_started"] > 1:
                                    self._stats["browser_restarts"] += 1
                        # Use an inner task so the caller only sees the final
                        # outcome: a dead browser can be rebuilt once in place.
                        inner = _PoolTask(request=task.request, done=threading.Event(), discarded=task.discarded)
                        inner.enqueued_at = task.enqueued_at
                        inner.sticky_key = task.sticky_key
                        self._handle_task(browser, contexts, inner)
                        if (inner.error is not None and attempt == 0 and not task.discarded.is_set()
                                and not self._browser_alive(browser)):
                            attempt += 1
                            LOGGER.warning("Browser target closed during a task; rebuilding once")
                            for context in contexts.values():
                                with suppress(Exception):
                                    context.close()
                            contexts.clear()
                            with suppress(Exception):
                                browser.close()
                            browser = None
                            continue
                        task.result = inner.result
                        task.error = inner.error
                        task.done.set()
                        break
                except BaseException as exc:
                    if not task.done.is_set():
                        task.error = exc
                        task.done.set()
                    LOGGER.warning("Scheduled browser worker task failed: %s", exc)
                with self._condition:
                    if task.discarded.is_set():
                        self._stats["tasks_discarded"] += 1
                    else:
                        self._stats["tasks_completed"] += 1
                    worker = self._workers.get(index)
                    if worker is not None:
                        worker.tasks_done += 1
                reason = self._retire_reason(index)
                if reason in {"closed", "task", "memory"}:
                    with self._condition:
                        if reason in {"task", "memory"}:
                            self._stats["task_retired" if reason == "task" else "memory_retired"] += 1
                        self._remove_worker_locked(index)
                    break
        except BaseException as exc:
            LOGGER.warning("Scheduled browser worker failed: %s", exc)
        finally:
            with self._condition:
                state = self._workers.pop(index, None)
                if state is not None:
                    state.alive = False
                    for task in state.queue:
                        if self._closed:
                            if not task.done.is_set():
                                task.error = RuntimeError("Browser worker unavailable")
                                task.done.set()
                        elif not task.discarded.is_set():
                            self._waiting.append(task)
                    state.queue.clear()
                self._drop_sticky_locked(index)
                # Unexpected worker death: do not busy-spawn forever. With no
                # live worker left, fail queued waiters instead of hanging them.
                if not self._closed and self._waiting and not self._workers:
                    for task in self._waiting:
                        if not task.done.is_set():
                            task.error = RuntimeError("Browser worker unavailable")
                            task.done.set()
                    self._waiting.clear()
                self._condition.notify_all()
            for context in contexts.values():
                with suppress(Exception):
                    context.close()
            if browser is not None:
                with suppress(Exception):
                    browser.close()
            if playwright_cm is not None:
                with suppress(Exception):
                    playwright_cm.__exit__(None, None, None)

    def close(self) -> None:
        with self._condition:
            if self._closed:
                return
            self._closed = True
            pending = list(self._waiting)
            self._waiting.clear()
            for worker in self._workers.values():
                pending.extend(worker.queue)
                worker.queue.clear()
                worker.alive = False
            self._workers.clear()
            self._sticky.clear()
            for task in pending:
                if not task.done.is_set():
                    task.error = RuntimeError("Browser pool is closed")
                    task.done.set()
            self._condition.notify_all()
            threads = list(self._threads)
        for thread in threads:
            thread.join(timeout=10.0)
