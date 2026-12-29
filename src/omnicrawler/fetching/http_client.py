from __future__ import annotations

import base64
import http.client
import json
import logging
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from contextlib import suppress
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, cast

from ..core.config import AppConfig
from ..core.errors import LoginFailedError, PermanentFetchError, PolicyBlockedError, ResponseTooLargeError
from ..core.models import CrawlRequest, FetchResult
from ..core.proxy_config import parse_proxy_endpoint
from ..core.utils import human_bytes, user_agent
from ..security.egress import EgressBroker, NetworkCapability
from ..security.policy import HostRateLimiter, NetworkTargetPolicy
from .keepalive import KeepAlivePool, make_connection, response_is_reusable
from .retry import backoff_seconds, parse_retry_config, retry_after_seconds
from .session import get_cookie_session
from .sync_deadline import (
    DeadlineHTTPResponse,
    ReadDeadline,
    SourceReadWindowExpired,
    check_read_deadline,
    classify_deadline,
    connection_timeout,
    refresh_socket_timeout,
    use_read_deadline,
)

LOGGER = logging.getLogger(__name__)


def _flatten_headers(headers: Any) -> dict[str, str]:
    """S4.5 P3#132：重复响应头逗号合并；兼容 dict（测试/mock）与 email.message（urllib）。"""
    get_all = getattr(headers, "get_all", None)
    if get_all is not None:
        return {k.lower(): ",".join(get_all(k, ())) for k in headers.keys()}
    return {str(k).lower(): str(v) for k, v in headers.items()}


@dataclass(frozen=True, slots=True)
class _KeepAliveOutcome:
    """一次 keep-alive 请求的结果：要么是最终响应，要么是"下一跳去哪"。

    ★ 为什么需要这个中间类型：重定向**不能**在 `with egress.request(...)` 内部递归，
      否则一个请求会被算成两个并发（见 `_keep_alive_fetch` 的注释）。
      用返回值把"下一跳"带出去，循环写在并发槽外面 —— 结构上就不可能嵌套。
    """

    result: FetchResult
    redirect_to: str | None
    drop_body: bool


class _CookieExtractionResponse:
    """把"已经读下来的响应头"伪装成 `http.client.HTTPResponse` 的形状，供
    `CookieJar.extract_cookies` 使用。

    ★ 为什么需要：`extract_cookies(response, request)` 只用到 `response.info()`
      和 `response.headers`（`email.message.Message` 接口）。标准库没有提供一个
      "只给头就能构造"的响应对象，所以这里做一个最小的。

    ★ 只做最小面：多实现一点都会变成"第二个 HTTP 响应类型"，反而难维护。
    """

    __slots__ = ("headers", "_message")

    def __init__(self, headers: Any) -> None:
        self.headers = headers
        self._message = headers

    def info(self) -> Any:
        return self._message

    def getheaders(self, name: str) -> list[str]:
        getter = getattr(self.headers, "get_all", None)
        return list(getter(name)) if getter is not None else []


#: 需要跟随的重定向状态码（与 urllib 的 `HTTPRedirectHandler` 口径一致）。
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})

#: 「复用的 keep-alive 连接已经死了」这一类异常。
#:
#: 服务端在空闲超时后通常会**静默关闭**连接，客户端要到下一次 `send`/`read`
#: 才发现。不同平台报的不是同一个异常：
#:
#: | 平台 | 典型异常 |
#: |---|---|
#: | Windows | `ConnectionAbortedError`（`WinError 10053`）|
#: | Linux/macOS | `ConnectionResetError` / `BrokenPipeError` |
#: | 对端干净关闭 | `http.client.RemoteDisconnected`（`BadStatusLine` 子类）|
#:
#: 只把它们用于「**复用**连接的首个请求」重试一次；新建连接报这些错说明是真故障。
_STALE_CONNECTION_ERRORS: tuple[type[BaseException], ...] = (
    ConnectionResetError,
    ConnectionAbortedError,
    BrokenPipeError,
    http.client.RemoteDisconnected,
    http.client.BadStatusLine,
    # ★ 也接 `OSError`：`sendall` 里对端已关的 socket 在不同 Windows 版本上报的
    #   errno 不一样（10053 / 10054 / 10038 都见过），它们都是 `OSError` 但不是
    #   上面任一具体子类。
    #
    #   这不放宽安全性：重试**只发生一次**，且**只在连接是从池里复用的**时候
    #   （见调用点）。新建连接立刻 `OSError` 说明是真故障，照原样抛出。
    OSError,
)


@lru_cache(maxsize=1)
def _accept_encoding() -> str:
    """S2.5.6：按**进程内**已安装的解码库声明 Accept-Encoding（br/zstd）。

    结果只取决于已安装的包（进程内不变），因此缓存——此前每次 ``fetch()`` 都
    对同一份包做两次 ``__import__`` 探测。
    """
    value = "gzip, deflate"
    for package_name, token in (("brotli", "br"), ("zstandard", "zstd")):
        try:
            __import__(package_name)
            value += f", {token}"
        except ImportError:
            pass
    return value


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Keep the original 3xx as HTTPError. Never open a second destination."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(
        self,
        target_policy: NetworkTargetPolicy,
        max_redirects: int,
        egress: EgressBroker | None = None,
        capability: NetworkCapability | None = None,
        purpose: str = "redirect",
    ) -> None:
        super().__init__()
        self.target_policy = target_policy
        self.egress = egress
        self.capability = capability
        self.purpose = purpose
        self.max_redirections = max_redirects  # type: ignore[misc]
        self.max_repeats = min(4, max_redirects)  # type: ignore[misc]

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        if self.egress is not None:
            # urllib checks this *after* redirect_request. Refuse the same
            # loop here, before spending a request on a hop it will not open.
            visited = getattr(req, "redirect_dict", None)
            if visited is not None and (
                visited.get(resolved, 0) >= self.max_repeats or len(visited) >= self.max_redirections
            ):
                if isinstance(fp, http.client.HTTPResponse):
                    fp.close()
                raise urllib.error.HTTPError(req.full_url, code, self.inf_msg + msg, headers, fp)
        # Constructing the next Request does not connect. Let urllib reject
        # unsupported method/status combinations before consuming a slot.
        try:
            redirected = super().redirect_request(req, fp, code, msg, headers, resolved)
        except urllib.error.HTTPError:
            # Keep the standard error response with its owner. Fetchers may
            # need its bounded body for an explicit authentication check.
            raise
        except BaseException:
            if isinstance(fp, http.client.HTTPResponse):
                with suppress(OSError):
                    fp.close()
            raise
        if redirected is None:
            # The standard error handler still owns the current response.
            return None
        try:
            if self.egress is not None:
                self.egress.authorize(
                    redirected.full_url,
                    purpose=self.purpose,
                    headers={str(key): str(value) for key, value in req.header_items()},
                    capability=self.capability,
                    _before_handoff=check_read_deadline,
                )
            else:
                self.target_policy.require(redirected.full_url)
        except BaseException:
            if isinstance(fp, http.client.HTTPResponse):
                with suppress(OSError):
                    fp.close()
            raise
        if isinstance(fp, http.client.HTTPResponse):
            # urllib otherwise drains the entire redirect body via an unbounded read().
            fp.close()
        return redirected


class _ApprovedConnectionMixin:
    """Connect to a policy-approved address literal without resolving twice."""

    target_policy: NetworkTargetPolicy
    host: str
    port: int
    timeout: Any
    source_address: tuple[str, int] | None

    def _install_approved_connector(self, target_policy: NetworkTargetPolicy) -> None:
        self.target_policy = target_policy
        self._create_connection = self._create_approved_connection  # type: ignore[attr-defined]

    def _create_approved_connection(
        self,
        _address: tuple[str, int],
        timeout: Any = None,
        source_address: tuple[str, int] | None = None,
    ) -> socket.socket:
        addresses = self.target_policy.approved_addresses(self.host, self.port)
        last_error: OSError | None = None
        for address in addresses:
            try:
                # address is a numeric literal returned by the approved DNS lookup;
                # socket.create_connection therefore cannot switch to a later DNS answer.
                sock = socket.create_connection((address, self.port), connection_timeout(timeout), source_address)
                try:
                    # Stdlib HTTPSConnection inherits this timeout for TLS.
                    refresh_socket_timeout(sock)
                except BaseException:
                    sock.close()
                    raise
                return sock
            except OSError as exc:
                last_error = exc
        if last_error is not None:
            raise last_error
        raise OSError(f"没有可连接的已批准地址: {self.host}:{self.port}")


class PinnedHTTPConnection(_ApprovedConnectionMixin, http.client.HTTPConnection):
    response_class = DeadlineHTTPResponse

    def __init__(self, host: str, *, target_policy: NetworkTargetPolicy, **kwargs: Any) -> None:
        super().__init__(host, **kwargs)
        self._install_approved_connector(target_policy)


class PinnedHTTPSConnection(_ApprovedConnectionMixin, http.client.HTTPSConnection):
    response_class = DeadlineHTTPResponse

    def __init__(self, host: str, *, target_policy: NetworkTargetPolicy, **kwargs: Any) -> None:
        super().__init__(host, **kwargs)
        self._install_approved_connector(target_policy)

    def connect(self) -> None:
        super().connect()
        refresh_socket_timeout(self.sock)

    def _tunnel(self) -> None:
        super()._tunnel()  # type: ignore[misc]  # stdlib's CONNECT method is not in typeshed.
        refresh_socket_timeout(self.sock)  # TLS must not receive a new full window after CONNECT.


class PinnedHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, target_policy: NetworkTargetPolicy) -> None:
        super().__init__()
        self.target_policy = target_policy

    def http_open(self, req):
        def connection(host: str, **kwargs: Any) -> PinnedHTTPConnection:
            return PinnedHTTPConnection(host, target_policy=self.target_policy, **kwargs)

        return self.do_open(connection, req)


class PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, target_policy: NetworkTargetPolicy, *, context: ssl.SSLContext) -> None:
        super().__init__(context=context)
        self.target_policy = target_policy
        self.context = context

    def https_open(self, req):
        def connection(host: str, **kwargs: Any) -> PinnedHTTPSConnection:
            return PinnedHTTPSConnection(host, target_policy=self.target_policy, **kwargs)

        return self.do_open(connection, req, context=self.context)


class ExplicitProxyHandler(urllib.request.ProxyHandler):
    """Use explicit no_proxy exceptions, never the Windows registry bypass list."""

    def proxy_open(self, req, proxy, protocol):
        bypass_environment = getattr(urllib.request, "proxy_bypass_environment", None)
        if req.host and bypass_environment is not None and bypass_environment(req.host):
            return None
        endpoint = parse_proxy_endpoint(proxy)
        parsed = urllib.parse.urlsplit(endpoint.server)
        original_protocol = req.type
        authority = parsed.netloc
        if endpoint.username is not None and endpoint.password is not None:
            credentials = endpoint.username + ":" + endpoint.password
            encoded = base64.b64encode(credentials.encode()).decode("ascii")
            req.add_header("Proxy-authorization", "Basic " + encoded)
        req.set_proxy(authority, parsed.scheme)
        if original_protocol == parsed.scheme or original_protocol == "https":
            return None
        return self.parent.open(req, timeout=req.timeout)


def build_safe_opener(
    config: AppConfig,
    *,
    target_policy: NetworkTargetPolicy | None = None,
    cookie_jar: Any | None = None,
    include_cookies: bool = True,
    egress: EgressBroker | None = None,
    capability: NetworkCapability | None = None,
    purpose: str = "redirect",
    allow_redirects: bool = True,
) -> urllib.request.OpenerDirector:
    """Build the shared redirect-safe, DNS-pinned urllib opener.

    A configured proxy is treated as a trusted network boundary: the proxy socket
    itself is pinned and validated, while origin DNS resolution is delegated to the
    proxy. With no configured proxy, environment proxy variables are deliberately
    ignored so they cannot silently bypass the direct-connection policy.
    """

    http = config.section("http")
    policy = target_policy or NetworkTargetPolicy(config)
    handlers: list[Any] = []
    if include_cookies and cookie_jar is not None:
        handlers.append(urllib.request.HTTPCookieProcessor(cookie_jar))
    handlers.append(
        _NoRedirectHandler() if config.trial or not allow_redirects else SafeRedirectHandler(
            policy,
            int(http.get("max_redirects", 10)),
            egress,
            capability,
            purpose,
        )
    )
    proxy = str(http.get("proxy") or "").strip()
    if proxy:
        policy.require(parse_proxy_endpoint(proxy).server)
        handlers.append(ExplicitProxyHandler({"http": proxy, "https": proxy}))
    else:
        handlers.append(urllib.request.ProxyHandler({}))
    verify = bool(http.get("verify_tls", True))
    context = ssl.create_default_context() if verify else ssl._create_unverified_context()
    handlers.extend((PinnedHTTPHandler(policy), PinnedHTTPSHandler(policy, context=context)))
    return urllib.request.build_opener(*handlers)


def _pinned_factory(
    target_policy: Any, *, verify: bool, context: Any
) -> Any:
    """造一个「连接到**已批准 IP**」的连接工厂（keep-alive 路径专用）。

    ★ 与 `PinnedHTTPSConnection` 同一条安全判据：端口与 IP 都来自
      `target_policy.approved_addresses()`，绝不在传输层重新解析域名
      （那会重新引入 DNS rebinding 的时间窗）。
    """

    def factory(host: str, *, port: int, timeout: float) -> http.client.HTTPConnection:
        addresses = target_policy.approved_addresses(host, int(port))
        if not addresses:
            raise OSError(f"没有可连接的已批准地址: {host}:{port}")
        # ★ 固定到第一个已批准地址：保持"这一次请求连哪一个"是确定且可审计的。
        pinned = str(addresses[0])
        if port == 443:
            conn: http.client.HTTPConnection = _PinnedHostHTTPS(
                host, port=port, timeout=timeout, context=context, pinned=pinned
            )
        else:
            conn = _PinnedHostHTTP(host, port=port, timeout=timeout, pinned=pinned)
        return conn

    return factory


class _PinnedHostHTTP(http.client.HTTPConnection):
    """连到**指定 IP** 的 HTTP 连接（`Host` 头仍是原域名）。"""

    response_class = DeadlineHTTPResponse

    def __init__(self, host: str, *, port: int, timeout: float, pinned: str) -> None:
        super().__init__(host, port=port, timeout=timeout)
        self._pinned = pinned

    def connect(self) -> None:
        self.sock = socket.create_connection((self._pinned, self.port), connection_timeout(self.timeout))
        refresh_socket_timeout(self.sock)


class _PinnedHostHTTPS(http.client.HTTPSConnection):
    """连到**指定 IP** 的 HTTPS 连接（SNI 与证书校验仍用原域名）。"""

    response_class = DeadlineHTTPResponse

    def __init__(
        self, host: str, *, port: int, timeout: float, context: Any, pinned: str
    ) -> None:
        super().__init__(host, port=port, timeout=timeout, context=context)
        self._pinned = pinned
        self._tls_context = context

    def connect(self) -> None:
        sock = socket.create_connection((self._pinned, self.port), connection_timeout(self.timeout))
        # ★ `server_hostname` 必须是**原域名**：这样 SNI 与证书校验都对得上，
        #   而 TCP 目标仍是已批准的 IP。两者都是安全必需，少一个就是漏洞。
        with sock:  # wrap_socket transfers ownership to the SSL socket.
            refresh_socket_timeout(sock)
            self.sock = self._tls_context.wrap_socket(sock, server_hostname=self.host)
        refresh_socket_timeout(self.sock)


class HTTPFetcher:
    """同步 HTTP 抓取器。

    线程约束（A-P3-15）：本实例与其 opener / cookie_jar 绑定，默认按线程局部
    使用（见 ``pipeline/core.py`` per-thread 实例化）；``_login_done`` 登录态由
    ``_login_lock`` 保护，供未来跨线程复用时避免并发重复登录，不改变现有
    线程局部实例化口径。登录失败不置位成功标志，下次 ``fetch`` 可重试。
    """

    def __init__(
        self,
        config: AppConfig,
        limiter: HostRateLimiter | None = None,
        egress: EgressBroker | None = None,
        capability: NetworkCapability | None = None,
        purpose: str = "fetch",
    ) -> None:
        self.config = config
        self.http = config.section("http")
        self.limiter = limiter or HostRateLimiter(float(self.http.get("delay_seconds", 1)))
        self.target_policy = NetworkTargetPolicy(config)
        self.egress = egress or EgressBroker(config, policy=self.target_policy)
        self.capability = capability
        self.purpose = purpose
        self.cookie_session = get_cookie_session(config)
        self.cookie_jar = self.cookie_session.jar
        limit = self.http.get("max_redirects")
        self.opener = build_safe_opener(
            config,
            target_policy=self.target_policy,
            cookie_jar=self.cookie_jar,
            egress=self.egress,
            capability=self.capability,
            purpose=self.purpose,
            allow_redirects=not (type(limit) is int and limit == 0),
        )
        self._login_done = False
        self._login_lock = threading.Lock()
        # ★ 2026-11-27：keep-alive 连接槽。**默认关闭**（`http.keep_alive` 默认 false），
        #   关闭时下面的 fetch 走原来那条 urllib 路径，行为逐字节相同。
        #   开启后可省掉每页一次的 DNS+TCP+TLS 建连（实测 10 页 14.0s → 3.7s）。
        self._keep_alive = bool(self.http.get("keep_alive", False))
        self._pool = KeepAlivePool() if self._keep_alive else None
        self._tls_verify = bool(self.http.get("verify_tls", True))
        self._tls_context: ssl.SSLContext | None = None

    def fetch(self, request: CrawlRequest, *, source_deadline: float | None = None) -> FetchResult:
        if self.egress.maximum_bytes:
            with self.egress.byte_request_scope(url=request.url):
                return self._fetch_without_byte_scope(request, source_deadline=source_deadline)
        return self._fetch_without_byte_scope(request, source_deadline=source_deadline)

    def _fetch_without_byte_scope(self, request: CrawlRequest, *, source_deadline: float | None = None) -> FetchResult:
        self._ensure_login()
        # S2.1.4：retries 为总尝试次数（0 表示不重试，max(1,...) 保证至少一次）；
        # retry_on_status 由配置驱动，默认与 DEFAULTS/RETRYABLE_STATUS 一致
        retries = max(1, int(self.http.get("retries", 3)))
        retry_cfg = parse_retry_config(self.http)
        timeout = float(self.http.get("timeout_seconds", 25))
        max_bytes = int(self.http.get("max_response_bytes", 50_000_000))
        # S2.5.6：按已安装的解码库声明 Accept-Encoding（br/zstd 支持时启用）
        accept_encoding = _accept_encoding()
        headers = {
            "User-Agent": str(self.http.get("user_agent", user_agent())),
            "Accept": "*/*",
            "Accept-Encoding": accept_encoding,
            **{str(k): str(v) for k, v in self.http.get("headers", {}).items()},
            **{str(k): str(v) for k, v in self.config.section("source").get("headers", {}).items()},
            **request.headers,
        }
        last_error: Exception | None = None
        read_only = self.purpose == "fetch" and request.method.upper() in {"GET", "HEAD"} and request.body is None
        for attempt in range(retries):
            request.meta["_fetch_attempts"] = attempt + 1
            self.limiter.wait(request.url)
            end = self.egress.runtime_deadline if read_only else None
            # The ordinary one-attempt opener can share the source's read
            # cutoff. Sessions, keep-alive and retry/backoff remain unchanged.
            source_first = (source_deadline is not None and read_only and retries == 1 and not self._keep_alive
                            and timeout > 0 and (end is None or source_deadline < end))
            transport_end = source_deadline if source_first else end
            deadline = (ReadDeadline(transport_end, timeout, source_window=source_first)
                        if transport_end is not None else None)
            if source_first and deadline is not None:
                deadline.remaining()  # Already out of window: do not admit a request.
            if self._keep_alive and request.method.upper() in {"GET", "HEAD"}:
                # ★ keep-alive 只用于**幂等的 GET/HEAD**：POST 等带副作用的请求复用连接
                #   会在服务端"已处理但连接中断"时产生重放风险，收益也不值这个风险。
                try:
                    with use_read_deadline(deadline):
                        return self._keep_alive_fetch(
                            request, timeout=timeout, max_bytes=max_bytes, headers=headers
                        )
                except (ResponseTooLargeError, PolicyBlockedError):
                    raise
                except (urllib.error.URLError, OSError, TimeoutError, ConnectionError) as exc:
                    last_error = exc
                    self.egress.record_failure(request.url, error=str(exc))
                    if attempt + 1 >= retries:
                        raise
                    time.sleep(backoff_seconds(
                        attempt,
                        base=retry_cfg["base_seconds"],
                        maximum=retry_cfg["max_seconds"],
                        jitter=retry_cfg["jitter"],
                    ))
                    continue
            started = time.perf_counter()
            raw_request = urllib.request.Request(
                request.url,
                data=request.body,
                headers=headers,
                method=request.method.upper(),
            )
            try:
                with self.egress.request(
                    request.url,
                    purpose=self.purpose,
                    headers=headers,
                    capability=self.capability,
                    read_only=read_only,
                    _before_handoff=deadline.remaining if source_first and deadline is not None else None,
                ), use_read_deadline(deadline), classify_deadline():
                    check_read_deadline()
                    try:
                        opened = self.opener.open(raw_request, timeout=timeout)
                    except urllib.error.HTTPError as error:
                        # urllib reports even a normal conditional 304 as an exception.
                        try:
                            check_read_deadline()
                        except (SourceReadWindowExpired, TimeoutError):
                            error.close()
                            raise
                        raise
                    with opened as response:
                        check_read_deadline()
                        # S4.5 P3#132：重复响应头不再丢失（get_all 逗号合并，Set-Cookie 亦保留）
                        response_headers = _flatten_headers(response.headers)
                        declared = response_headers.get("content-length", "")
                        if request.method.upper() == "HEAD" or getattr(response, "status", None) in (204, 304):
                            declared = "0"
                        if declared.isdigit() and int(declared) > max_bytes:
                            raise ResponseTooLargeError(f"响应超过大小限制: {human_bytes(int(declared))} > {human_bytes(max_bytes)}")
                        check_read_deadline()
                        wire_body = self.egress.read_body(response, max_bytes, url=response.geturl(), declared=declared)
                        check_read_deadline()
                        if len(wire_body) > max_bytes:
                            raise ResponseTooLargeError(f"响应超过大小限制: > {human_bytes(max_bytes)}")
                        self.egress.record_success(response.geturl())
                        body = self._decode_content(
                            wire_body, response_headers.get("content-encoding", ""), max_bytes
                        )
                        self.cookie_session.save()
                        return FetchResult(
                            request=request,
                            final_url=response.geturl(),
                            status=int(getattr(response, "status", 200)),
                            headers=response_headers,
                            body=body,
                            elapsed_seconds=time.perf_counter() - started,
                        )
            except urllib.error.HTTPError as exc:
                last_error = exc
                if self.config.section("source").get("auth_check") and request.kind != "asset" and exc.code != 304:
                    from .authentication import check_authentication

                    response_headers = _flatten_headers(exc.headers)
                    with exc:
                        wire_body = self.egress.read_body(
                            exc, max_bytes, url=exc.geturl() or request.url, declared=response_headers.get("content-length", "")
                        )
                    if len(wire_body) > max_bytes:
                        raise ResponseTooLargeError(
                            f"响应超过大小限制: > {human_bytes(max_bytes)}"
                        ) from exc
                    check_authentication(self.config, FetchResult(
                        request, exc.geturl() or request.url, exc.code, response_headers,
                        self._decode_content(wire_body, response_headers.get("content-encoding", ""), max_bytes),
                        time.perf_counter() - started,
                    ))
                else:
                    exc.close()
                if exc.code == 304:
                    self.egress.record_success(request.url)
                    response_headers = _flatten_headers(exc.headers)
                    return FetchResult(
                        request=request,
                        final_url=exc.geturl() or request.url,
                        status=304,
                        headers=response_headers,
                        body=b"",
                        elapsed_seconds=time.perf_counter() - started,
                        meta={"not_modified": True},
                    )
                if exc.code not in retry_cfg["status_codes"] or attempt + 1 >= retries:
                    raise PermanentFetchError(f"HTTP {exc.code}: {request.url}") from exc
                self.egress.record_failure(request.url, error=f"HTTP {exc.code}")
                wait = retry_after_seconds(dict(exc.headers.items()))
                if wait is None:
                    wait = backoff_seconds(
                        attempt,
                        base=retry_cfg["base_seconds"],
                        maximum=retry_cfg["max_seconds"],
                        jitter=retry_cfg["jitter"],
                    )
                else:
                    # B03-002：Retry-After 封顶（默认 60s），与异步路径对齐，防恶意头无限长睡。
                    cap = float(self.http.get("retry_after_cap_seconds", 60))
                    if wait > cap:
                        wait = cap
                time.sleep(wait)
            except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
                last_error = exc
                self.egress.record_failure(request.url, error=str(exc))
                if attempt + 1 >= retries:
                    raise
                time.sleep(backoff_seconds(
                    attempt,
                    base=retry_cfg["base_seconds"],
                    maximum=retry_cfg["max_seconds"],
                    jitter=retry_cfg["jitter"],
                ))
        assert last_error is not None
        raise last_error

    def _keep_alive_fetch(self, request: CrawlRequest, *, timeout: float, max_bytes: int,
                          headers: dict[str, str]) -> FetchResult:
        """走 keep-alive 连接取一页（`http.keep_alive: true` 时才用）。

        ★ 安全边界与 urllib 路径**完全一致**：先 `egress.request()`（预算/审计/凭据），
          再经"连接到已批准 IP"的工厂建连；`Host` 头与 TLS SNI 仍用原域名。

        ★ 2026-11-27 修：**必须自己跟随重定向**。第一版漏了这一步，实测 301 会被
          当成正文返回（`status=301, body=b"moved"`）—— 那是**静默的错误数据**：
          用户以为抓到了页面，实际拿到的是一个跳转提示。urllib 那条路径由
          `SafeRedirectHandler` 负责，这里必须补同一条。
        """
        # ★ 重定向用**循环**而不是递归，而且每一跳都要**先退出上一跳的 egress 并发槽**。
        #
        #   第一版把递归写在 `with self.egress.request(...)` 里面，于是：
        #
        #       egress.maximum_concurrency = 1  →  EgressBudgetExceededError: 网络并发预算已用尽
        #
        #   也就是"一个请求"被算成"两个并发请求"，把并发预算凭空翻了一倍。
        #   凡是把 `maximum_concurrency` 设成 1 做严格串行化的用户都会**每遇跳转就失败**。
        remaining = int(self.http.get("max_redirects", 10))
        current = request
        while True:
            outcome = self._keep_alive_once(
                current, timeout=timeout, max_bytes=max_bytes, headers=headers
            )
            if outcome.redirect_to is None:
                return outcome.result
            if remaining <= 0:
                raise PermanentFetchError(
                    f"重定向次数超过上限（{self.http.get('max_redirects', 10)}）: {request.url}"
                )
            remaining -= 1
            next_url = outcome.redirect_to
            # The next iteration performs full authorization before touching
            # the pool. A second counted preflight would debit this hop twice.
            if next_url == current.url:
                current = current
            else:
                current = CrawlRequest(
                    next_url,
                    method="GET" if outcome.drop_body else current.method,
                    headers=current.headers,
                    body=None if outcome.drop_body else current.body,
                    kind=current.kind,
                    render=current.render,
                    priority=current.priority,
                    depth=current.depth,
                    meta=current.meta,
                )

    def _keep_alive_once(
        self, request: CrawlRequest, *, timeout: float, max_bytes: int,
        headers: dict[str, str],
    ) -> _KeepAliveOutcome:
        """发**一次**请求（含一次 egress 并发槽）。跳转目标交回给调用方循环。"""
        parts = urllib.parse.urlsplit(request.url)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            raise ValueError(f"仅支持 http/https 的 keep-alive 请求: {request.url}")
        scheme = parts.scheme.casefold()
        host = parts.hostname
        port = parts.port or (443 if scheme == "https" else 80)
        if self._pool is None:
            raise RuntimeError("keep-alive 未启用")
        key = self._pool.key_for(scheme, host, port, verify=self._tls_verify)
        if self._tls_context is None:
            self._tls_context = (
                ssl.create_default_context() if self._tls_verify
                else ssl._create_unverified_context()
            )
        target = parts.path or "/"
        if parts.query:
            target = f"{target}?{parts.query}"
        send_headers = dict(headers)
        send_headers["Host"] = parts.netloc.rsplit("@", 1)[-1]
        # ★ 2026-11-27 修：**必须带上已保存的 cookie**。
        #
        #   第一版漏了这一步，实测同一份任务：
        #
        #       keep_alive=False  → b"cookie=sid=ABC123"   ← 正确
        #       keep_alive=True   → b"cookie=<none>"       ← 登录态完全失效
        #
        #   而 urllib 那条路径由 `HTTPCookieProcessor`（挂在 opener 上）负责。
        #   这在"需要登录"的任务上是致命的：服务端看到的每一条请求都是未登录的，
        #   于是要么抓不到数据、要么被踢回登录页。
        self._attach_cookies(request.url, send_headers)
        started = time.perf_counter()
        with self.egress.request(
            request.url, purpose=self.purpose, headers=send_headers, capability=self.capability,
            read_only=self.purpose == "fetch" and request.body is None,
        ), classify_deadline():
            check_read_deadline()
            # ★ 2026-11-27 修（CI 上真实红过）：**复用的连接可能已经死了**。
            #
            #   连接池只保留一条连接，服务端在空闲超时后通常会静默关闭它。
            #   客户端下一次 `send` 时才会发现 —— Windows 上是
            #   `ConnectionAbortedError: [WinError 10053]`，Linux 上多是
            #   `ConnectionResetError` / `BrokenPipeError` / `RemoteDisconnected`。
            #
            #   这不是"偶发"：任何 keep-alive 的客户端都会遇到，只是取决于
            #   服务端的空闲超时与本机调度。修前实测 CI 的 windows job 就红在这一条。
            #
            #   正确处理是 HTTP 客户端的常识（RFC 9112 §9.6）：**拿到已复用的连接
            #   时，若首个请求就失败于"连接已断"，丢弃它、换一条新连接重试一次**。
            #   换新连接后仍然失败 ⇒ 是真故障，照原样抛出。
            #
            #   只重试**复用**的连接，且只重试**一次** —— 新建的连接立刻失败
            #   说明问题不在"陈旧"，重试只是白白多打一次请求。
            for attempt in (0, 1):
                if attempt:
                    # Losing the reply cannot prove the first request was not sent.
                    # Reuse the concurrency slot, never the request grant.
                    self.limiter.wait(request.url)
                    check_read_deadline()
                    self.egress.authorize(
                        request.url, purpose=self.purpose, headers=send_headers, capability=self.capability,
                    )
                connection = self._pool.take(key)
                reused = connection is not None
                if connection is None:
                    connection = make_connection(
                        scheme, host, port,
                        timeout=timeout,
                        context=self._tls_context,
                        connection_factory=_pinned_factory(
                            self.target_policy, verify=self._tls_verify, context=self._tls_context,
                        ),
                    )
                try:
                    refresh_socket_timeout(connection.sock)
                    connection.request(
                        request.method.upper(), target, body=request.body, headers=send_headers,
                    )
                    response = connection.getresponse()
                except _STALE_CONNECTION_ERRORS as exc:
                    # take() already detached the connection from the pool.
                    connection.close()
                    self._pool.discard()
                    if isinstance(exc, TimeoutError):
                        check_read_deadline()
                    if reused and attempt == 0:
                        LOGGER.debug(
                            "keep-alive 复用连接已断（%s），换新连接重试一次: %s",
                            request.url, type(sys.exc_info()[1]).__name__,
                        )
                        continue
                    raise
                break
            # 走到这里 `connection` 必然非 None（要么从池里取到、要么新建）；
            # 断言只是为了把类型收窄给 mypy —— 循环结束时它已确定有值。
            assert connection is not None  # noqa: S101 - 类型收窄，不是运行时校验
            try:
                check_read_deadline()
                status = int(response.status)
                response_headers = _flatten_headers(response.headers)
                # ★ 先把 `Set-Cookie` 收进 jar，再决定后续（含重定向）。
                #   不做这一步时登录永远建立不起来（服务端发的会话 cookie 每次都被丢）。
                self._store_response_cookies(request.url, response.headers)
                # ★ 重定向：**读完并丢弃响应体**（这样连接可复用），然后只把目标地址
                #   交回给调用方循环 —— 不在这里发下一跳，否则会嵌套持有 egress 并发槽。
                if status in _REDIRECT_STATUSES:
                    location = response_headers.get("location", "")
                    # No redirect body is needed. Discard instead of draining an unbounded stream.
                    response.close()
                    connection.close()
                    self._pool.discard()
                    next_url = urllib.parse.urljoin(request.url, location) if location else ""
                    return _KeepAliveOutcome(
                        result=FetchResult(
                            request=request, final_url=request.url, status=status,
                            headers=response_headers, body=b"",
                            elapsed_seconds=time.perf_counter() - started,
                        ),
                        redirect_to=next_url or None,
                        drop_body=status in {301, 302, 303},
                    )
                declared = response_headers.get("content-length", "")
                if request.method.upper() == "HEAD" or status in (204, 304):
                    declared = "0"
                if declared.isdigit() and int(declared) > max_bytes:
                    self._pool.discard()
                    raise ResponseTooLargeError(
                        f"响应超过大小限制: {human_bytes(int(declared))} > {human_bytes(max_bytes)}"
                    )
                check_read_deadline()
                wire_body = self.egress.read_body(response, max_bytes, url=request.url, declared=declared)
                check_read_deadline()
                if len(wire_body) > max_bytes:
                    self._pool.discard()
                    raise ResponseTooLargeError(
                        f"响应超过大小限制: > {human_bytes(max_bytes)}"
                    )
                self.egress.record_success(request.url)
                body = self._decode_content(
                    wire_body, response_headers.get("content-encoding", ""), max_bytes
                )
                if response_is_reusable(response.headers, status=status):
                    self._pool.give_back(key, connection)
                else:
                    response.close()
                    connection.close()
                    self._pool.discard()
                if not reused:
                    self._pool.created += 1
                self.cookie_session.save()
                return _KeepAliveOutcome(
                    result=FetchResult(
                        request=request,
                        final_url=request.url,
                        status=status,
                        headers=response_headers,
                        body=body,
                        elapsed_seconds=time.perf_counter() - started,
                    ),
                    redirect_to=None,
                    drop_body=False,
                )
            except BaseException:
                # 连接可能已损坏（半包 / 超时）⇒ 立刻丢弃，下次重新建
                response.close()
                connection.close()
                self._pool.discard()
                raise

    def _attach_cookies(self, url: str, headers: dict[str, str]) -> None:
        """把 cookie jar 里**属于这个 URL** 的 cookie 拼进 `Cookie` 头。

        ★ 用标准库的 `CookieJar.add_cookie_header`，而不是自己拼：
          它负责 domain / path / secure / expires 的全部匹配规则。
          自己实现一版必然在边界（子域、路径前缀、HttpOnly）上出错。

        ★ 它要一个"像 urllib Request"的对象（需要 `host`/`type`/`unverifiable`/
          `get_full_url`/`has_header`/`add_unredirected_header`/`header_items`）——
          直接传一个真实 `urllib.request.Request` 最省事，也最不容易漂移。
        """
        try:
            probe = urllib.request.Request(url)
            for key, value in headers.items():
                if key.casefold() != "cookie":
                    probe.add_header(key, value)
            self.cookie_jar.add_cookie_header(probe)
            cookie = probe.get_header("Cookie")
        except Exception:  # noqa: BLE001 - cookie 拼装失败不得让抓取整条失败
            LOGGER.debug("keep-alive 拼装 Cookie 头失败，按无 cookie 发送", exc_info=True)
            return
        if cookie:
            headers["Cookie"] = cookie

    def _store_response_cookies(self, url: str, headers: Any) -> None:
        """把响应的 `Set-Cookie` 存进 jar（与 urllib 的 `HTTPCookieProcessor` 同职责）。

        ★ 不做这一步时，**登录永远建立不起来**：服务端发的会话 cookie 每次都被丢掉。
        """
        set_cookies = headers.get_all("Set-Cookie") if hasattr(headers, "get_all") else None
        if not set_cookies:
            return
        try:
            probe = urllib.request.Request(url)
            # CookieJar.extract_cookies 的类型标注要求 HTTPResponse，但它只用
            # info() / headers（email.message.Message 接口）。这里给一个最小实现，
            # 类型上用 cast 说明"我们知晓这个形状差异"，而不是伪造继承。
            fake = cast(Any, _CookieExtractionResponse(headers))
            self.cookie_jar.extract_cookies(fake, probe)
        except Exception:  # noqa: BLE001 - 存 cookie 失败不得影响本次响应
            LOGGER.debug("keep-alive 保存响应 cookie 失败", exc_info=True)

    def _ensure_login(self) -> None:
        # A-P3-15：双检锁——已完成直接返回；持锁后复查，避免并发重复登录。
        if self._login_done:
            return
        with self._login_lock:
            if self._login_done:
                return
            login = self.config.section("source").get("login")
            if not login:
                return
            url = str(login.get("url", ""))
            if not url:
                raise ValueError("source.login.url不能为空")
            method = str(login.get("method", "POST")).upper()
            content_type = str(login.get("content_type", "application/x-www-form-urlencoded"))
            body, payload_headers = encode_request_payload(method, login.get("fields", {}), content_type)
            headers = {
                "User-Agent": str(self.http.get("user_agent", user_agent())),
                **payload_headers,
                **{str(k): str(v) for k, v in login.get("headers", {}).items()},
            }
            self.limiter.wait(url)
            raw = urllib.request.Request(url, data=body, headers=headers, method=method)
            with self.egress.request(url, purpose="login", headers=headers):
                try:
                    opened = self.opener.open(raw, timeout=float(self.http.get("timeout_seconds", 25)))
                except urllib.error.HTTPError as exc:
                    # urllib raises for HTTP failures before returning a response.
                    # Only report the status: the URL, reason and form may contain secrets.
                    status = exc.code
                    exc.close()
                    raise LoginFailedError.for_status(status) from None
                with opened as response:
                    self.egress.read_body(response, 1024 * 1024, url=response.geturl())
                    status = int(getattr(response, "status", 200))
                    if status >= 400:
                        raise LoginFailedError.for_status(status)
                    self.egress.record_success(response.geturl())
            self._login_done = True
            self.cookie_session.save()

    @staticmethod
    def _decode_content(body: bytes, encoding: str, max_bytes: int) -> bytes:
        encoding = encoding.lower()
        if encoding == "br":
            return HTTPFetcher._decode_br(body, max_bytes)
        if encoding == "zstd":
            return HTTPFetcher._decode_zstd(body, max_bytes)
        if encoding not in {"gzip", "deflate"}:
            return body
        window_bits = zlib.MAX_WBITS | 16 if encoding == "gzip" else zlib.MAX_WBITS
        try:
            result = HTTPFetcher._bounded_decompress(body, window_bits, max_bytes)
        except zlib.error:
            if encoding != "deflate":
                raise
            result = HTTPFetcher._bounded_decompress(body, -zlib.MAX_WBITS, max_bytes)
        return result

    @staticmethod
    def _decode_br(body: bytes, max_bytes: int) -> bytes:
        # S2.5.6：br 解码；未安装 brotli 时显式报错，不再把压缩字节当正文
        try:
            import brotli
        except ImportError as exc:
            raise ValueError("响应使用 br 压缩但未安装 brotli（pip install brotli）") from exc
        # FINAL-S2：分块限流解压——原实现先全量 decompress 再查长度，50MB 压缩体
        # 可膨胀出数十 GB 直接 OOM（gzip/zstd 均已限流，此处补齐对称防御）。
        decompressor_cls = getattr(brotli, "Decompressor", None)
        if decompressor_cls is None:
            # 官方 brotli 与 brotlicffi 均提供增量 API；缺失时 fail-closed 而非回退全量解压
            raise ValueError("当前 brotli 实现缺少增量解压 API，拒绝无上限解压")
        decompressor = decompressor_cls()
        chunks: list[bytes] = []
        total = 0
        view = memoryview(body)
        step = 65536
        try:
            for offset in range(0, len(view), step):
                piece = bytes(decompressor.process(view[offset:offset + step]))
                if piece:
                    total += len(piece)
                    if total > max_bytes:
                        raise ResponseTooLargeError(f"解压后响应超过大小限制: > {human_bytes(max_bytes)}")
                    chunks.append(piece)
            if not bool(getattr(decompressor, "is_finished", lambda: True)()):
                raise ValueError("压缩响应不完整")
        except brotli.error as exc:
            raise ValueError(f"brotli 解压失败: {exc}") from exc
        return b"".join(chunks)

    @staticmethod
    def _decode_zstd(body: bytes, max_bytes: int) -> bytes:
        # S2.5.6：zstd 解码；未安装 zstandard 时显式报错
        try:
            import zstandard
        except ImportError as exc:
            raise ValueError("响应使用 zstd 压缩但未安装 zstandard（pip install zstandard）") from exc
        try:
            result = zstandard.ZstdDecompressor().decompress(body, max_output_size=max_bytes)
        except zstandard.ZstdError as exc:
            raise ValueError(f"zstd 解压失败: {exc}") from exc
        if len(result) > max_bytes:
            raise ResponseTooLargeError(f"解压后响应超过大小限制: > {human_bytes(max_bytes)}")
        return result

    @staticmethod
    def _bounded_decompress(body: bytes, window_bits: int, max_bytes: int) -> bytes:
        decompressor = zlib.decompressobj(window_bits)
        result = decompressor.decompress(body, max_bytes + 1)
        if len(result) > max_bytes or decompressor.unconsumed_tail:
            raise ResponseTooLargeError(f"解压后响应超过大小限制: > {human_bytes(max_bytes)}")
        result += decompressor.flush(max_bytes + 1 - len(result))
        if len(result) > max_bytes:
            raise ResponseTooLargeError(f"解压后响应超过大小限制: > {human_bytes(max_bytes)}")
        if not decompressor.eof:
            try:
                raise ValueError("压缩响应不完整")
            finally:
                del decompressor
        return result


def encode_request_payload(method: str, payload: Any, content_type: str) -> tuple[bytes | None, dict[str, str]]:
    if payload is None:
        return None, {}
    if "json" in content_type:
        return json.dumps(payload, ensure_ascii=False).encode("utf-8"), {"Content-Type": "application/json"}
    return urllib.parse.urlencode(payload, doseq=True).encode("utf-8"), {
        "Content-Type": "application/x-www-form-urlencoded"
    }
