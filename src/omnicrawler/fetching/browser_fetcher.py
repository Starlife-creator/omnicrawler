from __future__ import annotations

import logging
import os
import shutil
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..core.config import AppConfig
from ..core.errors import (
    BrowserNavigationIncompleteError,
    EgressBudgetExceededError,
    EgressDisabledError,
    ResponseTooLargeError,
    TaskQuotaExhaustedError,
)
from ..core.models import CrawlRequest, FetchResult
from ..core.utils import human_bytes
from ..runtime.resource_profiles import effective_browser_pool
from ..security.egress import EgressBroker, _RuntimeExpiredError
from ..security.policy import HostRateLimiter, NetworkTargetPolicy
from .browser_data import collect_virtual_items, remaining_ms, render_deadline, render_stop
from .browser_engines import (
    BrowserAction as BrowserAction,
)
from .browser_engines import (
    BrowserEngine as BrowserEngine,
)
from .browser_engines import (
    PlaywrightAdapter,
    SeleniumAdapter,
    _action_locator,
    run_actions,
)
from .browser_engines import (
    _dispatch_action as _dispatch_action,
)
from .browser_guards import _Watchdog
from .browser_guards import (
    strip_cross_origin_credentials as strip_cross_origin_credentials,
)
from .browser_launch import require_owned_startup_budget, resolve_browser_runtime
from .browser_pool import PlaywrightPool, ScheduledPlaywrightPool, browser_read_only_navigation
from .browser_pool import (
    _PoolTask as _PoolTask,
)
from .browser_trial import FieldRenderRequest, TrialResources
from .selenium_bidi import SeleniumBiDiAdapter

LOGGER = logging.getLogger(__name__)


class SeleniumRuntimeUnavailableError(RuntimeError):
    """The renderer cannot complete its mandatory network interception."""


# ---------------------------------------------------------------------------
# Unified browser action protocol
# ---------------------------------------------------------------------------


class BrowserFetcher:
    """Render-engine fetcher that drives Playwright or Selenium via the unified action protocol."""

    def __init__(self, config: AppConfig, limiter=None, egress: EgressBroker | None = None) -> None:
        """Configure the fetcher, rate limiter, and egress guard.

        Args:
            config: Fully-resolved application configuration.
            limiter: Optional shared :class:`HostRateLimiter` instance.
            egress: Optional shared :class:`EgressBroker` for policy enforcement.
        """
        self.config = config
        self.runtime_versions: dict[str, str] = {}
        self.limiter = limiter or HostRateLimiter(float(config.section("http").get("delay_seconds", 1)))
        self.target_policy = NetworkTargetPolicy(config)
        self.egress = egress or EgressBroker(config, policy=self.target_policy)
        self._playwright_pool: PlaywrightPool | None = None
        self.trial_resources: TrialResources | None = None
        self._pool_lock = threading.Lock()

    def close(self) -> None:
        """Shut down the browser pool and release all worker threads."""
        with self._pool_lock:
            if self._playwright_pool is not None:
                self._playwright_pool.close()
                self._playwright_pool = None

    def __enter__(self) -> BrowserFetcher:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def fetch(self, request: CrawlRequest) -> FetchResult:
        """Render ``request`` in a browser and return the page result.

        Routes through the configured engine (Playwright or Selenium),
        executing browser actions and capturing API responses.  Egress
        policy is enforced before, during, and after navigation.

        Args:
            request: The crawl request with ``render=True``.

        Returns:
            A :class:`FetchResult` containing the rendered page content.
        """
        require_owned_startup_budget(self.config)
        try:
            check_headroom = (
                not self.config.trial and not isinstance(request, FieldRenderRequest)
                and urlsplit(request.url).scheme in {"http", "https"}
                and (self.egress.maximum_requests or self.egress.maximum_bytes
                     or self.egress.runtime_deadline is not None)
            )
            if check_headroom:
                # Host pacing is local (host string and monotonic sleep only).
                # A stop during that wait wins over quota denial, while both
                # still stop before target resolution or browser startup.
                self.limiter.wait(request.url)
                self.egress.require_request_headroom(request.url, purpose="browser")
            with self.egress.request(
                request.url,
                purpose="browser",
                headers=request.headers,
                count_request=False,
            ):
                if not check_headroom:
                    self.limiter.wait(request.url)
                engine = resolve_browser_runtime(self.config).driver_kind
                if isinstance(request, FieldRenderRequest) and engine != "playwright":
                    raise PermissionError("只读字段补证需要 Playwright")
                if self.config.trial and (engine != "playwright" or self.trial_resources is None
                                          or request.method != "GET" or request.body):
                    raise PermissionError("浏览器试跑仅允许由任务管线授权的 Playwright GET 页面")
                if engine == "playwright":
                    result = self._playwright(request)
                elif engine == "selenium":
                    try:
                        result = self._selenium(request)
                    except SeleniumRuntimeUnavailableError as exc:
                        browser = self.config.section("browser")
                        if browser.get("selenium_fallback_engine") != "playwright" or self.config.section("session").get("persist_cookies") or browser.get("persist_profile") or self.config.section("source").get("auth_check"):
                            raise
                        LOGGER.warning("Selenium安全拦截不可用，公开任务改用Playwright；运行结果记录降级")
                        result = self._playwright(request)
                        result.meta["renderer_fallback"] = {"requested": "selenium", "effective": "playwright", "reason": type(exc).__name__}
                else:
                    raise ValueError("browser.engine只能是playwright或selenium")
            self.egress.record_success(result.final_url)
            return result
        except _RuntimeExpiredError as exc:
            if (browser_read_only_navigation(self.config, request)
                    and resolve_browser_runtime(self.config).driver_kind == "playwright"):
                raise TaskQuotaExhaustedError(str(exc)) from exc
            raise
        except (BrowserNavigationIncompleteError, PermissionError):
            raise
        except Exception as exc:
            self.egress.record_failure(request.url, error=str(exc))
            raise

    def _playwright(self, request: CrawlRequest) -> FetchResult:
        if require_owned_startup_budget(self.config):
            return PlaywrightPool.fetch_with_owned_startup(self.config, self.target_policy, self.egress, request)
        try:
            import playwright.sync_api  # noqa: F401
        except ImportError as exc:
            raise RuntimeError("缺少Playwright，请安装 omnicrawler[browser] 并运行 playwright install chromium") from exc
        with self._pool_lock:
            if self._playwright_pool is None:
                size = effective_browser_pool(
                    self.config, int(self.config.section("browser").get("pool_size", 2))
                )
                scheduler = str(self.config.section("browser").get("pool_scheduler", "legacy")).lower()
                pool_class = ScheduledPlaywrightPool if scheduler == "scheduled" else PlaywrightPool
                self._playwright_pool = pool_class(
                    self.config, self.target_policy, max(1, min(size, 8)), self.egress
                )
                if self.config.trial:
                    self._playwright_pool.trial_resources = self.trial_resources
        return self._playwright_pool.fetch(request)

    @staticmethod
    def _run_actions(page, actions) -> None:
        run_actions(actions, PlaywrightAdapter(page))

    @staticmethod
    def _action_locator(page, action):
        """locator 解析（实现已迁至 browser_engines._action_locator；此处保留入口）。"""
        return _action_locator(page, action)

    def _selenium(self, request: CrawlRequest) -> FetchResult:
        try:
            from selenium import webdriver
            from selenium.webdriver.chrome.service import Service
        except ImportError as exc:
            raise RuntimeError("缺少Selenium，请安装 omnicrawler[selenium]") from exc
        spec = resolve_browser_runtime(self.config)
        firefox = spec.engine_family == "firefox"
        if firefox and self.config.section("browser").get("persist_profile"):
            raise RuntimeError("Selenium Firefox 不支持此 Chromium 持久配置，不会改用空白会话")
        # Scope the owned Chromium deadline to explicitly bounded, plain
        # browser tasks. Do not repurpose the account or general driver timeout.
        browser = self.config.section("browser")
        source = self.config.section("source")
        runtime_end = (
            getattr(self.egress, "runtime_deadline", None)
            if not firefox and self.config.source_kind == "browser"
            and browser_read_only_navigation(self.config, request)
            and not browser.get("persist_profile") and not self.config.section("session").get("persist_cookies")
            and not source.get("auth_check") and not source.get("headers")
            and not self.config.section("http").get("headers") and not request.headers
            and not request.meta.get("account") and urlsplit(request.url).scheme in {"http", "https"}
            else None
        )

        def check_runtime() -> None:
            if runtime_end is not None and time.monotonic() >= runtime_end:
                raise TaskQuotaExhaustedError("网络运行时间预算已用尽")

        check_runtime()
        options: webdriver.FirefoxOptions | webdriver.ChromeOptions
        if firefox:
            firefox_options = webdriver.FirefoxOptions()
            options = firefox_options
        else:
            chrome_options = webdriver.ChromeOptions()
            options = chrome_options
        # Request a WebDriver BiDi endpoint before the session starts; the
        # egress guard must be installed before the first navigation.
        options.enable_bidi = True
        # BiDi 需要 Chrome 显式开启 + 禁用后台定时器节流——macOS 节能会节流
        # BiDi WebSocket 事件，导致拦截事件流静默挂起（v0.9.1 macOS CI 实测，
        # Linux 无此行为故此前未暴露）。--enable-bidi 对应 ChromeDriver 129+
        # 的 BiDi 握手要求。
        if not firefox:
            options.add_argument("--enable-bidi")
            options.add_argument("--disable-background-timer-throttling")
        # Classic commands must not wait for a navigation paused by our BiDi
        # intercept. Navigate through BiDi below and await document readiness
        # before issuing classic element/page-source commands.
        options.page_load_strategy = "none"
        # P2-2：可选持久化 Chromium profile（按 host+account 维度分配）。
        # 开关：browser.persist_profile = true（默认 false，保持旧行为）
        persist = bool(self.config.section("browser").get("persist_profile", False))
        profile_dir: Path | None = None
        if persist:
            host = (urlsplit(request.url).hostname or "").casefold()
            account = str(request.meta.get("account") or self.config.section("session").get("name", "default"))
            try:
                from .profile_registry import ProfileRegistry
            except Exception:  # noqa: BLE001
                ProfileRegistry = None  # type: ignore[assignment,misc]
            if ProfileRegistry is not None and host:
                registry = ProfileRegistry(self.config.workspace / "browser_profiles")
                profile = registry.acquire(host, account=account)
                profile_dir = profile.ensure()
                options.add_argument(f"--user-data-dir={profile_dir}")
        binary = spec.executable_path or ("" if firefox else os.environ.get("OMNICRAWL_CHROME_BINARY", "").strip())
        if binary:
            options.binary_location = binary
        if spec.headless:
            options.add_argument("-headless" if firefox else "--headless=new")
            if not firefox:
                options.add_argument("--disable-gpu")
        verify_tls = spec.verify_tls
        if firefox:
            options.accept_insecure_certs = not verify_tls
        for argument in spec.launch_args:
            options.add_argument(argument)
        if not verify_tls:
            LOGGER.warning("浏览器路径 verify_tls=false：TLS 校验已关闭（仅限受控内网站点）")
        started = time.monotonic()
        driver: webdriver.Chrome | webdriver.Firefox
        try:
            if firefox:
                from selenium.webdriver.firefox.service import Service as FirefoxService

                geckodriver = os.environ.get("OMNICRAWL_GECKODRIVER", "").strip() or shutil.which("geckodriver")
                if not geckodriver:
                    raise RuntimeError("Selenium Firefox 需要本机 GeckoDriver，未启动其他浏览器")
                driver = webdriver.Firefox(service=FirefoxService(executable_path=geckodriver), options=firefox_options)
            else:
                driver_path = os.environ.get("OMNICRAWL_SELENIUM_DRIVER", "").strip() or shutil.which("chromedriver") or ""
                driver = webdriver.Chrome(service=self._chrome_service(Service, driver_path), options=chrome_options)
        except Exception as exc:
            if profile_dir is not None:
                raise RuntimeError("持久化浏览器启动失败，请关闭占用此任务会话的窗口、检查驱动，再重新登录后恢复；未切换到空白会话") from exc
            else:
                raise
        capabilities = getattr(driver, "capabilities", {})
        if isinstance(capabilities, dict):
            chrome = capabilities.get("chrome", {})
            driver_version = (capabilities.get("moz:geckodriverVersion") if firefox else
                              chrome.get("chromedriverVersion") if isinstance(chrome, dict) else None)
            values = {"browser": capabilities.get("browserVersion"), "driver": driver_version}
            for name, value in values.items():
                version = value.split()[0] if isinstance(value, str) and value.strip() else ""
                if len(version) <= 64 and version.replace(".", "").isdigit():
                    self.runtime_versions[name] = version
        guard_failed = threading.Event()
        service_pid = driver.service.process.pid
        owned_children: list[Any] = []
        cleanup_lock = threading.Lock()
        def stop_owned_driver() -> None:
            nonlocal owned_children
            # A retiring driver cannot receive more route admissions.
            guard_failed.set()
            with cleanup_lock:
                try:
                    import psutil
                except ImportError:
                    driver.service.stop()
                    return
                try:
                    owned_children = psutil.Process(service_pid).children(recursive=True)
                except psutil.Error:
                    pass
                for child in owned_children:
                    try:
                        child.kill()
                    except psutil.Error:
                        pass
                driver.service.stop()
        guard_response_events = False
        selenium_budget_blocked = [False]
        try:
            # A stuck renderer or interception command must not leave owned
            # processes running. A classic quit command can itself queue behind
            # the stuck command, so the watchdog stops only this driver's tree.
            # FINAL-D2：秒数提为局部变量，超时消息与构造同源（不再硬编码 90）
            watchdog_seconds = float(self.config.section("http").get("selenium_watchdog_seconds", 90))
            watchdog = _Watchdog(
                watchdog_seconds,
                on_timeout=stop_owned_driver,
                until=runtime_end,
            )
            with watchdog:
                browser_config = self.config.section("browser")
                deadline = render_deadline(browser_config, watchdog_seconds)
                should_stop = render_stop(self.config.workspace)
                if runtime_end is not None:
                    should_stop()
                    check_runtime()
                # Bound BiDi command waits as well as classic HTTP commands;
                # closing the driver alone does not wake Selenium's reply poll.
                client_config = getattr(getattr(driver, "command_executor", None), "client_config", None)
                if client_config is not None and hasattr(client_config, "websocket_timeout"):
                    client_config.websocket_timeout = min(
                        float(client_config.websocket_timeout or 30), watchdog_seconds,
                        float(self.config.section("http").get("timeout_seconds", 60)),
                    )
                guard_response_events = self._install_selenium_guard(
                    driver, failure=guard_failed, stop_driver=stop_owned_driver, navigation_url=request.url,
                    budget_blocked=selenium_budget_blocked,
                )
                driver.set_page_load_timeout(min(remaining_ms(deadline) / 1000, float(self.config.section("http").get("timeout_seconds", 60))))
                # ChromeDriver can block network.continueRequest behind a
                # classic page-source/navigation command waiting on that same
                # paused request. A BiDi navigation allows interception commands
                # to progress concurrently and completes before classic reads.
                context = driver.current_window_handle
                driver.browsing_context.navigate(context=context, url=request.url, wait="complete")
                if runtime_end is not None:
                    should_stop()
                    check_runtime()
                adapter = SeleniumBiDiAdapter(driver, context)
                if browser_config.get("readiness", {}).get("response_url"):
                    raise ValueError("Selenium data readiness does not support response_url; use Playwright")
                readiness = run_actions(
                    browser_config.get("actions", []), adapter, trace=request.meta.get("_browser_action_trace"),
                    read=adapter.read_snapshot, readiness=browser_config.get("readiness", {}),
                    should_stop=should_stop, deadline=deadline,
                ) or {}
                final_url, body = adapter.read_document(min(remaining_ms(deadline) / 1000,
                                                           float(self.config.section("http").get("timeout_seconds", 60))))
                collection_status = readiness if readiness.get("completeness") == "partial" else {}
                collection = browser_config.get("collection", {})
                if collection:
                    if collection.get("item_selector") != self.config.section("extract").get("item_selector"):
                        raise ValueError("browser collection item_selector must equal extract.item_selector")
                    html, collection_status = collect_virtual_items(adapter.read_snapshot, collection,
                        should_stop=should_stop, deadline=deadline,
                        maximum_bytes=int(self.config.section("http").get("max_response_bytes", 50_000_000)))
                    body = html.encode("utf-8")
                should_stop()
                check_runtime()
                remaining_ms(deadline)
            if watchdog.fired:
                if watchdog.absolute_deadline_fired:
                    raise TaskQuotaExhaustedError("网络运行时间预算已用尽")
                # FINAL-D2：秒数取自实际配置，不再硬编码 90（与 :561 构造同源）
                raise RuntimeError(
                    f"Selenium 操作超过看门狗 {watchdog_seconds:.0f}s 未完成（可能 BiDi 拦截事件流挂起）"
                )
            self.egress.authorize(final_url, purpose="browser", count_request=False)
        except Exception as exc:
            if runtime_end is not None:
                if isinstance(exc, _RuntimeExpiredError):
                    raise TaskQuotaExhaustedError(str(exc)) from exc
                if isinstance(exc, PermissionError):
                    raise  # A stop or a policy/budget denial is not renderer fallback.
                if "watchdog" in locals() and watchdog.absolute_deadline_fired:
                    render_stop(self.config.workspace)()
                    raise TaskQuotaExhaustedError("网络运行时间预算已用尽") from exc
            if guard_failed.is_set() or ("watchdog" in locals() and watchdog.fired):
                raise SeleniumRuntimeUnavailableError("Selenium BiDi拦截命令未完成") from exc
            raise
        finally:
            if guard_failed.is_set() or ("watchdog" in locals() and watchdog.fired):
                stop_owned_driver()
            else:
                driver.quit()
        maximum = int(self.config.section("http").get("max_response_bytes", 50_000_000))
        if len(body) > maximum:
            raise ResponseTooLargeError(f"浏览器页面超过大小限制: {human_bytes(len(body))} > {human_bytes(maximum)}")
        if not guard_response_events:
            # Fake/legacy drivers without BiDi response events keep the old
            # document-only charge; a real BiDi driver counted every response.
            self.egress.record_response(len(body), url=final_url)
        return FetchResult(request, final_url, 200, {"content-type": "text/html; charset=utf-8"}, body, time.monotonic() - started,
                           {"data_readiness": readiness, "collection": collection_status,
                            **({"browser_egress_budget_blocked": True} if selenium_budget_blocked[0] else {})})

    @staticmethod
    def _chrome_service(service_cls: Any, driver_path: str) -> Any:
        if not driver_path:
            from ..core.runtime_paths import application_dir, is_frozen

            if is_frozen():
                expected = application_dir() / "runtime" / "selenium" / "chromedriver.exe"
                if not expected.is_file():
                    # F38：标称离线自包含便携包缺内置驱动时，绝不触发 Selenium Manager 联网下载
                    raise RuntimeError(
                        f"未找到内置 ChromeDriver（{expected}）。请重新解压完整便携包，"
                        "或设置 OMNICRAWL_SELENIUM_DRIVER 指向可用驱动。"
                    )
                # F38：冻结模式只用内置驱动，绝不落到 Service() 的联网回退
                driver_path = str(expected)
        return service_cls(executable_path=driver_path) if driver_path else service_cls()

    def _install_selenium_guard(
        self, driver: Any, *, failure: threading.Event | None = None, stop_driver: Any = None,
        navigation_url: str | None = None, budget_blocked: list[bool] | None = None,
    ) -> bool:
        """Use WebDriver BiDi interception so Selenium subrequests cannot bypass policy."""

        egress_config = self.config.section("egress")
        if egress_config.get("allow_unintercepted_selenium", False):
            # P9-B2（B03-007/008）：opt-out 已废弃并忽略——Selenium 子请求强制
            # BiDi 拦截（fail-closed），配置存在时显式告警而非静默放行。
            LOGGER.warning(
                "egress.allow_unintercepted_selenium=true 已废弃并忽略："
                "Selenium 子请求强制经过 BiDi 拦截与出口策略，无法绕过"
            )
        # S2.5.12：默认启用 BiDi 拦截；experimental 显式关闭时 fail-closed 提示
        if not egress_config.get("experimental_selenium_bidi_guard", True):
            raise RuntimeError(
                "Selenium逐请求拦截已显式关闭（egress.experimental_selenium_bidi_guard=false），"
                "子请求将绕过网络策略；请改用Playwright"
            )
        try:
            network = driver.network

            url_leases: dict[str, list[int]] = {}
            lease_lock = threading.Lock()

            def release_one_lease(url: str) -> None:
                token: int | None = None
                with lease_lock:
                    pending = url_leases.get(url)
                    if pending:
                        token = pending.pop()
                        if not pending:
                            url_leases.pop(url, None)
                if token is not None:
                    self.egress.release_concurrency_slot(token)

            def require_live_owner() -> None:
                if failure is not None and failure.is_set():
                    raise EgressDisabledError("Selenium 驱动已退出或拦截失效，禁止新请求")

            def guard(request: Any) -> None:
                url = str(getattr(request, "url", ""))
                lease_taken = False

                def before_handoff() -> None:
                    nonlocal lease_taken
                    require_live_owner()
                    if navigation_url and url == navigation_url:
                        return
                    token = self.egress.acquire_concurrency_slot(url, purpose="browser")
                    with lease_lock:
                        url_leases.setdefault(url, []).append(token)
                    lease_taken = True

                try:
                    require_live_owner()
                    headers = getattr(request, "headers", {}) or {}
                    keyword: dict[str, Any] = {"purpose": "browser", "headers": headers if isinstance(headers, dict) else {},
                                               "_before_handoff": before_handoff}
                    self.egress.authorize(url, **keyword)
                    require_live_owner()
                except PermissionError as exc:
                    if lease_taken:
                        release_one_lease(url)
                    if budget_blocked is not None and isinstance(exc, EgressBudgetExceededError):
                        budget_blocked[0] = True
                    request.fail()
                except Exception as exc:
                    if lease_taken:
                        release_one_lease(url)
                    LOGGER.warning("BiDi 出口校验失败，阻止请求: %s", type(exc).__name__)
                    request.fail()
                else:
                    try:
                        request.continue_request()
                    except Exception as exc:
                        if lease_taken:
                            release_one_lease(url)
                        # macOS 上 selenium BiDi continue_request 等待命令响应可能超时
                        # （WebDriverException: Timed out waiting for response to BiDi
                        # command，selenium 4.47 + Chrome 151 已知组合问题）。异常发生在
                        # selenium 回调线程，不逃逸到主流程——记录并尝试 fail，避免请求
                        # 永久挂起导致 driver.get() 卡死。
                        LOGGER.error(
                            "BiDi continue_request 失败（%s）: %s，尝试 fail_request",
                            request.url, exc,
                        )
                        if failure is not None:
                            failure.set()
                        if stop_driver is not None:
                            stop_driver()
                        else:
                            try:
                                request.fail()
                            except Exception as fail_exc:
                                LOGGER.error("BiDi fail_request 也失败: %s", fail_exc)

            if callable(getattr(network, "clear_request_handlers", None)):
                # Current Selenium reconciles deferred decisions once per request.
                network.add_request_handler(guard)
            else:
                network.add_request_handler("before_request", guard)

            events_attached = False
            if callable(getattr(network, "add_event_handler", None)):
                def response_completed(event: Any) -> None:
                    try:
                        response = getattr(event, "response", None)
                        if not isinstance(response, dict):
                            return
                        response_url = str(response.get("url") or "")
                        if not response_url:
                            return
                        release_one_lease(response_url)
                        body_size = response.get("bodySize")
                        if type(body_size) is int and body_size > 0:
                            try:
                                self.egress.record_response(body_size, url=response_url)
                            except PermissionError:
                                if budget_blocked is not None:
                                    budget_blocked[0] = True
                                if failure is not None:
                                    failure.set()
                    except Exception as exc:  # noqa: BLE001 - a bad event cannot grant budget
                        LOGGER.debug("Selenium BiDi 响应记账失败: %s", exc)

                try:
                    network.add_event_handler("response_completed", response_completed)
                    events_attached = True
                except Exception as exc:  # noqa: BLE001
                    LOGGER.debug("Selenium 响应事件订阅不可用: %s", exc)
            return events_attached
        except Exception as exc:
            raise RuntimeError(
                "Selenium BiDi 逐请求拦截不可用；请改用Playwright"
            ) from exc

    @staticmethod
    def _run_selenium_actions(driver: Any, actions: list[dict[str, Any]]) -> None:
        """Execute the portable browser action contract with Selenium."""
        run_actions(actions, SeleniumAdapter(driver))


def register(registry) -> None:
    registry.register_fetcher("browser", BrowserFetcher)
