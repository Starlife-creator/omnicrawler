from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
import urllib.parse
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import httpx

from ..core.auth_policy import login_transport_error
from ..core.config import AppConfig
from ..core.errors import PermanentFetchError, ResponseTooLargeError, TaskQuotaExhaustedError
from ..core.models import CrawlRequest, FetchResult
from ..core.proxy_config import parse_proxy_endpoint
from ..core.utils import human_bytes, user_agent
from ..security.egress import EgressBroker, _RuntimeExpiredError
from ..security.policy import HostRateLimiter, NetworkTargetPolicy
from .retry import backoff_seconds, parse_retry_config, retry_after_seconds

# P2-3：按域名并发配额 + 三阶段钩子（延迟导入实例化，失败即回退默认）
try:
    from .domain_semaphore import DomainConcurrencyLimiter
except Exception:  # noqa: BLE001
    DomainConcurrencyLimiter = None  # type: ignore[assignment,misc]
try:
    from .hooks import FetchHooks
except Exception:  # noqa: BLE001
    FetchHooks = None  # type: ignore[assignment,misc]
# P3-1：Mirror Registry 镜像路由（延迟导入；未启用时完全为 None，零开销直通）
try:
    from ..sources.mirror_registry import MirrorRegistry
except Exception:  # noqa: BLE001
    MirrorRegistry = None  # type: ignore[assignment,misc]

LOGGER = logging.getLogger(__name__)

# A-P3-1：跨事件循环客户端表容量上限；超出后先回收已关闭循环残留，再 FIFO 淘汰最旧条目。
_MAX_LOOP_CLIENTS = 32


class _PinnedAsyncNetworkBackend:
    """Duck-typed httpcore network backend that pins every socket to a
    policy-approved address literal (S1.3.5 DNS 重绑定防护)。

    连接目标前经 ``approved_addresses`` 单次解析并校验，之后只连返回的
    地址字面量，不再二次解析主机名（消除 TOCTOU 窗口）。
    """

    def __init__(self, inner: Any, target_policy: NetworkTargetPolicy) -> None:
        self._inner = inner
        self._policy = target_policy

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> Any:
        addresses = await asyncio.to_thread(self._policy.approved_addresses, host, port)
        last_error: OSError | None = None
        for address in addresses:
            try:
                return await self._inner.connect_tcp(
                    address,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except OSError as exc:
                last_error = exc
        if last_error is not None:
            raise last_error
        raise OSError(f"没有可连接的已批准地址: {host}:{port}")

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Any = None,
    ) -> Any:
        return await self._inner.connect_unix_socket(path, timeout=timeout, socket_options=socket_options)

    async def sleep(self, seconds: float) -> None:
        return await self._inner.sleep(seconds)


class HTTPXAsyncFetcher:
    """HTTPX异步抓取器；可由Pipeline选择，也可在插件中批量调用fetch_many。"""

    def __init__(
        self,
        config: AppConfig,
        limiter=None,
        egress: EgressBroker | None = None,
        *,
        hooks: Any | None = None,
    ) -> None:
        if error := login_transport_error("httpx_async", config.section("source").get("login")):
            raise ValueError(error)
        self.config = config
        delay = float(config.section("http").get("delay_seconds", 1))
        # S2.5.48：单请求与批量请求共用同一限速器实例（按主机），
        # 消除单/批并发下实际速率翻倍
        self.limiter = limiter or HostRateLimiter(delay)
        self.target_policy = NetworkTargetPolicy(config)
        self.egress = egress or EgressBroker(config, policy=self.target_policy)
        # P2-3：双层并发限速器（全局 + 按域名）
        self._domain_limiter: Any = None
        if DomainConcurrencyLimiter is not None:
            try:
                global_limit = int(config.section("crawl").get("concurrency", 4))
                per_domain = int(config.section("crawl").get("per_domain_concurrency", 0))
                self._domain_limiter = DomainConcurrencyLimiter(
                    global_limit, per_domain_limit=per_domain
                )
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("初始化 DomainConcurrencyLimiter 失败，回退单层 semaphore: %s", exc)
                self._domain_limiter = None
        # P2-3：三阶段钩子（类型兼容：FetchHooks 或自定义等价对象）
        self.hooks = hooks if hooks is not None else (FetchHooks() if FetchHooks is not None else None)
        # P3-1：Mirror Registry（mirrors.enabled=false 或缺省时 registry 为空实例，enabled=False，零开销）
        self._mirror_registry: Any = None
        if MirrorRegistry is not None:
            try:
                mr = MirrorRegistry(config)
                if mr.enabled:
                    self._mirror_registry = mr
                    LOGGER.info("MirrorRegistry 已启用：%d 组镜像", mr.group_count)
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("初始化 MirrorRegistry 失败，跳过镜像路由: %s", exc)
                self._mirror_registry = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._client: httpx.AsyncClient | None = None
        # 跨事件循环缓存：插件线程各自的 loop 各自持有客户端（S1.5.8）
        self._loop_clients: dict[int, tuple[asyncio.AbstractEventLoop, Any]] = {}
        # A-P3-3：关闭期线程安全锁 + 关闭诊断台账（关闭路径可观测、可单测）。
        self._close_lock = threading.Lock()
        self._closed = False
        self.close_diagnostics: list[dict[str, str]] = []

    def _build_client(self) -> Any:
        """Build a fresh httpx AsyncClient wired to the current policy."""
        import httpx

        http = self.config.section("http")
        limits = httpx.Limits(max_connections=int(self.config.section("crawl").get("concurrency", 4)))
        headers = {
            "User-Agent": str(http.get("user_agent", user_agent())),
            **http.get("headers", {}), **self.config.section("source").get("headers", {}),
        }
        raw_proxy = http.get("proxy")
        proxy = str(raw_proxy).strip() if raw_proxy else None
        if proxy:
            self.target_policy.require(parse_proxy_endpoint(proxy).server)
        transport = httpx.AsyncHTTPTransport(
            verify=bool(http.get("verify_tls", True)),
            proxy=proxy,
            limits=limits,
        )
        self._pin_transport_dns(transport)
        return httpx.AsyncClient(
            headers=headers,
            timeout=float(http.get("timeout_seconds", 25)),
            follow_redirects=False,
            transport=transport,
        )

    def _client_for(self, loop: asyncio.AbstractEventLoop) -> Any:
        """Return an httpx client bound to *loop*, creating per-loop instances as needed.

        不强制 set_event_loop：客户端与其事件循环一一绑定，跨循环复用同一
        客户端会触发 "Future attached to a different loop"（S1.5.8）。
        """
        if loop is self._loop and self._client is not None and not loop.is_closed():
            return self._client
        entry = self._loop_clients.get(id(loop))
        if entry is not None and not entry[0].is_closed():
            return entry[1]
        client = self._build_client()
        with self._close_lock:
            self._loop_clients[id(loop)] = (loop, client)
            self._evict_loop_clients()
        return client

    def _evict_loop_clients(self) -> None:
        """回收已关闭循环残留条目，并把循环客户端表压到 ``_MAX_LOOP_CLIENTS`` 以内。

        容量超限时只丢弃最旧条目的引用（其生命周期由对应事件循环负责关闭），
        不在同步路径里跨循环调用 ``aclose``，避免 ``Future attached to a different loop``。
        调用方须持有 ``self._close_lock``（A-P3-3 线程安全）。
        """
        stale = [key for key, (stale_loop, _) in self._loop_clients.items() if stale_loop is None or stale_loop.is_closed()]
        for key in stale:
            self._loop_clients.pop(key, None)
        while len(self._loop_clients) > _MAX_LOOP_CLIENTS:
            oldest_key = next(iter(self._loop_clients), None)
            if oldest_key is None:
                break
            self._loop_clients.pop(oldest_key, None)

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        """Lazily create and reuse a persistent event loop for the sync ``fetch`` path."""
        if self._loop is None or self._loop.is_closed():
            loop = asyncio.new_event_loop()
            client = self._build_client()
            with self._close_lock:
                self._loop = loop
                self._client = client
                self._loop_clients[id(loop)] = (loop, client)
                self._evict_loop_clients()
        return self._loop

    def _pin_transport_dns(self, transport: Any) -> None:
        """把传输底层连接池的网络后端替换为 DNS 固定后端（S1.3.5）。

        FINAL-S7：钉扎依赖 httpcore 私有属性（``_pool._network_backend``）。
        默认按 ``http.dns_fail_closed=true`` 硬失败，避免安全控制随依赖漂移
        无感退化；只有用户显式接受风险并配置为 false 时才告警降级。
        ``OMNICRAWL_ASYNC_DNS_PIN_FAIL_CLOSED=1`` 可在外层环境强制恢复硬失败。
        """
        import httpcore

        pool = getattr(transport, "_pool", None)
        if pool is None or not hasattr(pool, "_network_backend"):
            message = (
                "异步 DNS 固定未生效：httpcore 传输缺少 _pool/_network_backend"
                f"（httpcore {getattr(httpcore, '__version__', '?')}，内部结构变化?），"
                "拒绝回退为未钉扎传输；仅在明确接受风险时设置 http.dns_fail_closed=false。"
            )
            fail_closed = bool(self.config.section("http").get("dns_fail_closed", True))
            force_fail_closed = os.environ.get(
                "OMNICRAWL_ASYNC_DNS_PIN_FAIL_CLOSED", ""
            ).strip().lower() in {"1", "true", "yes"}
            if fail_closed or force_fail_closed:
                raise RuntimeError(message)
            LOGGER.warning("%s", message)
            return
        pool._network_backend = _PinnedAsyncNetworkBackend(
            pool._network_backend, self.target_policy
        )

    def close(self) -> None:
        """Clean up all per-loop clients and the persistent event loop（线程安全、幂等）。

        A-P3-3：关闭期单个客户端/事件循环异常不再静默吞掉——逐条记入
        ``close_diagnostics`` 并写诊断日志；其余资源继续关闭。重复调用安全返回。
        """
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
            clients = list(self._loop_clients.values())

        for loop, client in clients:
            if loop is not None and not loop.is_closed() and client is not None:
                try:
                    loop.run_until_complete(client.aclose())
                except Exception as exc:  # noqa: BLE001 —— 单个关闭失败不阻断其余资源清理
                    self.close_diagnostics.append({
                        "stage": "client.aclose",
                        "error": f"{type(exc).__name__}: {exc}",
                    })
                    LOGGER.warning("关闭代理客户端失败（已记录诊断，继续清理其余资源）: %s", exc)

        with self._close_lock:
            self._loop_clients.clear()
            self._client = None
            if self._loop is not None and not self._loop.is_closed():
                # A quota stop can leave nested HTTPX body generators pending
                # finalization. Only drain the loop owned by this fetcher.
                try:
                    self._loop.run_until_complete(self._loop.shutdown_asyncgens())
                except Exception as exc:
                    self.close_diagnostics.append({
                        "stage": "loop.shutdown_asyncgens",
                        "error": f"{type(exc).__name__}: {exc}",
                    })
                try:
                    self._loop.close()
                except Exception as exc:  # noqa: BLE001
                    self.close_diagnostics.append({
                        "stage": "loop.close",
                        "error": f"{type(exc).__name__}: {exc}",
                    })
                    LOGGER.warning("关闭持久事件循环失败（已记录诊断）: %s", exc)
                finally:
                    self._loop = None

    def fetch(self, request: CrawlRequest) -> FetchResult:
        loop = self._ensure_loop()
        return loop.run_until_complete(self._fetch_one(request))

    async def fetch_many(self, requests: list[CrawlRequest]) -> list[FetchResult | Exception]:
        running_loop = asyncio.get_running_loop()
        client = self._client_for(running_loop)
        global_limit = int(self.config.section("crawl").get("concurrency", 4))
        # P2-3：若 DomainConcurrencyLimiter 可用（双层限速），则不用单层 semaphore；
        # 否则回退为原先的单层全局 semaphore
        domain_limiter = self._domain_limiter
        fallback_sem = (
            asyncio.Semaphore(global_limit) if domain_limiter is None else None
        )

        async def guarded(request: CrawlRequest):
            try:
                if domain_limiter is not None:
                    async with domain_limiter.acquire(request.url):
                        return await self._guarded_one(client, request)
                assert fallback_sem is not None
                async with fallback_sem:
                    return await self._guarded_one(client, request)
            except Exception as exc:  # Per-request result, not batch cancellation.
                return exc

        return list(await asyncio.gather(*(guarded(request) for request in requests)))

    async def _guarded_one(self, client, request: CrawlRequest) -> FetchResult:
        # P2-3：before_fetch 钩子（异常隔离）
        if self.hooks is not None and not getattr(self.hooks, "is_empty", lambda: False)():
            try:
                ctx: dict = {}
                if hasattr(self.hooks, "emit_before_fetch"):
                    request = await self.hooks.emit_before_fetch(request, ctx)
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("before_fetch 钩子分发失败，继续主流程: %s", exc)
                ctx = {}
        else:
            ctx = {}
        # P3-1：Mirror URL 改写；ctx 记录 canonical + 被选中 host，成功/失败回写健康分
        mirror_canonical: str | None = None
        mirror_picked_host: str | None = None
        original_url = request.url
        if self._mirror_registry is not None:
            try:
                rewritten, canonical = self._mirror_registry.rewrite_url(original_url)
                if canonical is not None and rewritten != original_url:
                    from urllib.parse import urlsplit as _urlsplit

                    mirror_canonical = canonical
                    mirror_picked_host = (_urlsplit(rewritten).hostname or "").casefold() or None
                    request = request.with_url(rewritten)
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("Mirror 路由失败，回退原 URL: %s", exc)
                mirror_canonical = None
                mirror_picked_host = None
        # S2.5.48：单/批统一同一限速器（to_thread 桥接同步等待）
        await asyncio.to_thread(self.limiter.wait, request.url)
        try:
            if self.egress.maximum_bytes:
                with self.egress.byte_request_scope(url=request.url):
                    result = await self._request(client, request)
            else:
                result = await self._request(client, request)
        except Exception as exc:
            if mirror_canonical and mirror_picked_host:
                try:
                    self._mirror_registry.record_failure(mirror_canonical, mirror_picked_host)
                except Exception as mr_exc:  # noqa: BLE001
                    LOGGER.warning("Mirror 失败回写异常: %s", mr_exc)
            if self.hooks is not None and hasattr(self.hooks, "emit_error"):
                try:
                    await self.hooks.emit_error(request, exc, ctx)
                except Exception as hook_exc:  # noqa: BLE001
                    LOGGER.warning("error hook 分发失败: %s", hook_exc)
            raise
        if mirror_canonical and mirror_picked_host:
            try:
                self._mirror_registry.record_success(mirror_canonical, mirror_picked_host)
            except Exception as mr_exc:  # noqa: BLE001
                LOGGER.warning("Mirror 成功回写异常: %s", mr_exc)
        # Mirror 改写后结果 final_url 可能指向 mirror host：覆盖为 original_url，保持业务层感知一致
        # （内部 record 的 "fetch from where" 仍保存在 meta["mirror_used"] 供审计）
        if mirror_picked_host and original_url != request.url:
            try:
                result = result.with_meta_update({"mirror_used": mirror_picked_host})
                if result.final_url == request.url:
                    result = result.with_final_url(original_url)
            except Exception:  # noqa: BLE001
                # FetchResult 无 with_* 时（旧 API），保留原样
                pass
        if self.hooks is not None and hasattr(self.hooks, "emit_after_fetch"):
            try:
                await self.hooks.emit_after_fetch(request, result, ctx)
            except Exception as hook_exc:  # noqa: BLE001
                LOGGER.warning("after_fetch 钩子分发失败: %s", hook_exc)
        return result

    async def _fetch_one(self, request: CrawlRequest) -> FetchResult:
        results = await self.fetch_many([request])
        result = results[0]
        if isinstance(result, Exception):
            raise result
        return result

    async def _limited_body(self, response: httpx.Response, maximum: int, method: str) -> bytes:
        # HTTPX yields decoded application bytes. Content-Length alone cannot
        # establish their size for compressed responses or transfer coding.
        declared = response.headers.get("content-length", "")
        length = None
        if method.upper() == "HEAD" or response.status_code in (204, 304):
            length = 0
        elif (declared.isdigit() and "transfer-encoding" not in response.headers
              and response.headers.get("content-encoding", "identity").lower() == "identity"):
            length = int(declared)
        with self.egress.body_grant(maximum, length=length, url=str(response.url)) as ticket:
            if length == 0:
                ticket.consumed = 0
                return b""
            # Never request an extra decoded chunk to probe EOF at the boundary.
            chunks = []
            size = 0
            chunk_size = ticket.limit if length is None else min(65536, ticket.limit)
            async for body in response.aiter_bytes(chunk_size=chunk_size):
                size += len(body)
                if size > ticket.limit or (length is None and size == ticket.limit):
                    ticket.consumed = size
                    if ticket.limit < maximum:
                        raise TaskQuotaExhaustedError("网络流量预算已用尽，无法确认响应完整")
                    raise ResponseTooLargeError("响应达到大小限制且无法确认完整性")
                chunks.append(body)
            ticket.consumed = size
            if length is not None and size != length:
                raise ConnectionError("响应提前结束，正文短于声明长度")
            return b"".join(chunks)

    @asynccontextmanager
    async def _read_stream(
        self,
        client: httpx.AsyncClient,
        method: str,
        url: str,
        headers: Mapping[str, str],
        content: bytes | None,
        *,
        read_only: bool,
    ) -> AsyncIterator[httpx.Response]:
        deadline = self.egress.runtime_deadline if read_only else None
        remaining = None if deadline is None else deadline - time.monotonic()
        if remaining is not None and remaining <= 0:
            raise _RuntimeExpiredError()

        # The HTTPX timeout is per I/O operation. This separate timer covers
        # headers AND the complete streamed body, even if it never goes idle.
        timer = asyncio.timeout(remaining)
        try:
            async with timer, client.stream(method, url, headers=headers, content=content) as response:
                yield response
        except TimeoutError as exc:
            if not timer.expired():
                raise
            # Remain inside the broker boundary: charge the handoff, settle
            # any reserved body and translate only this timer to a quota stop.
            raise _RuntimeExpiredError() from exc

    async def _request(self, client, request: CrawlRequest) -> FetchResult:
        import httpx

        http = self.config.section("http")
        # S2.1.4：retries 为总尝试次数（0 表示不重试）；retry_on_status 配置驱动
        retries = max(1, int(http.get("retries", 3)))
        retry_cfg = parse_retry_config(http)
        retry_statuses = retry_cfg["status_codes"]
        maximum = int(http.get("max_response_bytes", 50_000_000))
        max_redirects = int(http.get("max_redirects", 10))
        last: Exception | None = None
        for attempt in range(retries):
            started = time.perf_counter()
            try:
                current_url = request.url
                method = request.method
                content = request.body
                read_only = method.upper() in {"GET", "HEAD"} and content is None
                for redirect_count in range(max_redirects + 1):
                    purpose = "fetch" if redirect_count == 0 else "redirect"
                    with self.egress.request(
                        current_url, purpose=purpose, headers=request.headers,
                        read_only=read_only,
                    ):
                        async with self._read_stream(
                            client, method, current_url, request.headers, content, read_only=read_only,
                        ) as response:
                            if response.status_code in {301, 302, 303, 307, 308} and response.headers.get("location"):
                                if redirect_count >= max_redirects:
                                    raise PermanentFetchError(
                                        f"重定向次数超过上限: {redirect_count} > {max_redirects}"
                                    )
                                current_url = urllib.parse.urljoin(str(response.url), response.headers["location"])
                                if response.status_code == 303 or (
                                    response.status_code in {301, 302} and method.upper() not in {"GET", "HEAD"}
                                ):
                                    method, content = "GET", None
                                continue
                            auth_error = response.status_code >= 400 and bool(self.config.section("source").get("auth_check")) and request.kind != "asset"
                            if not auth_error:
                                response.raise_for_status()
                            declared = response.headers.get("content-length", "")
                            if declared.isdigit() and int(declared) > maximum:
                                raise ResponseTooLargeError(
                                        f"响应超过大小限制: {human_bytes(int(declared))} > {human_bytes(maximum)}"
                                    )
                            body = await self._limited_body(response, maximum, method)
                            if auth_error:
                                from .authentication import check_authentication

                                check_authentication(self.config, FetchResult(
                                    request, str(response.url), response.status_code,
                                    {key.lower(): value for key, value in response.headers.items()},
                                    body, time.perf_counter() - started,
                                ))
                                response.raise_for_status()
                            self.egress.record_success(str(response.url))
                            return FetchResult(
                                request, str(response.url), response.status_code,
                                {key.lower(): value for key, value in response.headers.items()},
                                body, time.perf_counter() - started,
                            )
                raise PermanentFetchError("重定向处理未得到最终响应")
            except (ResponseTooLargeError, PermanentFetchError):
                raise
            except httpx.HTTPStatusError as exc:
                last = exc
                if exc.response.status_code not in retry_statuses or attempt + 1 >= retries:
                    raise PermanentFetchError(
                        f"HTTP {exc.response.status_code}: {exc.request.url}"
                    ) from exc
                self.egress.record_failure(current_url, error=f"HTTP {exc.response.status_code}")
                wait = retry_after_seconds(exc.response.headers)
                if wait is None:
                    wait = backoff_seconds(
                        attempt,
                        base=retry_cfg["base_seconds"],
                        maximum=retry_cfg["max_seconds"],
                        jitter=retry_cfg["jitter"],
                    )
                else:
                    # S2.5.9：Retry-After 封顶（默认 60s），超限不再静默长睡
                    cap = float(http.get("retry_after_cap_seconds", 60))
                    if wait > cap:
                        LOGGER.warning(
                            "服务端 Retry-After=%ss 超过封顶 %ss，按 %ss 等待", wait, cap, cap
                        )
                        wait = cap
                await asyncio.sleep(wait)
            except httpx.TransportError as exc:
                last = exc
                self.egress.record_failure(current_url, error=str(exc))
                if attempt + 1 >= retries:
                    raise
                await asyncio.sleep(backoff_seconds(
                    attempt,
                    base=retry_cfg["base_seconds"],
                    maximum=retry_cfg["max_seconds"],
                    jitter=retry_cfg["jitter"],
                ))
        assert last is not None
        raise last


def register(registry) -> None:
    registry.register_fetcher("httpx_async", HTTPXAsyncFetcher)
