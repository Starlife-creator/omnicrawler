from __future__ import annotations

import json
import logging
import re
import secrets
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from ..core.config import AppConfig
from ..core.errors import (
    CredentialScopeError,
    EgressBudgetExceededError,
    EgressDisabledError,
    PolicyBlockedError,
    ResponseTooLargeError,
    TaskQuotaExhaustedError,
    TaskStoppedError,
)
from ..core.errors import _RuntimeExpiredError as _RuntimeExpiredError
from ..core.utils import utcnow
from . import tls_scope
from .policy import NetworkTargetPolicy, _bound_fifo

_SENSITIVE_HEADER = re.compile(
    # ★ 2026-12-02 补齐：末尾 $ 改成「结尾形式」，与 `fetching.browser_guards` 已有的
    #   `endswith("-api-key")` 判据同口径。实测缺陷：`x-custom-api-key` / `my-service-api-key`
    #   在**跨来源请求里会被剔除**（browser_guards 认得），但在**出网凭据作用域**里
    #   **不会被识别**—— 于是一个自定义名的 api-key 可以发给未授权的域。
    #   同一件事三份实现，只有一份带了后缀语义 —— 现在两份都带。
    r"^(?:authorization|proxy-authorization|cookie|set-cookie|x-auth-token)$|^(?:.*-)?api-key$",
    re.IGNORECASE,
)
_SENSITIVE_QUERY = re.compile(
    # ★ 2026-11-24 补：`sig` / `hmac` 是**预签名 URL**的标准参数名（下载链接、图床 CDN），
    # 而本仓是爬虫 —— 抓到的 URL 里带第三方签名是常态。此前只认 `signature`，
    # 于是 `?sig=...` 的整段签名原样进 append-only 审计链（永久留存，不可撤）。
    # `bearer` / `jwt` 同理：它们是凭据本身，不是「像凭据的普通参数」。
    #
    # 刻意**不**加：`nonce`（一次性随机数，不是凭据）、`code`（授权码要看场景，
    # 误拦会损失诊断价值）、`sp` / `se` / `sv`（Azure SAS 的权限/过期/版本位，
    # 不含密钥；密钥在 `sig` 里，已覆盖）。
    r"(token|key|secret|password|passwd|signature|sig|hmac|bearer|jwt|credential|auth|session|cookie)",
    re.IGNORECASE,
)
LOGGER = logging.getLogger(__name__)

# A-P3-1：熔断器主机表与能力令牌计数表容量上限（FIFO 淘汰最旧条目），防止长尾域名 /
# 海量一次性令牌把进程堆撑大；容量只影响冷缓存重新计票，不改变预算与熔断语义。
_CIRCUIT_MAX_HOSTS = 1024
_CAPABILITY_MAX_TOKENS = 512


def _domain_matches(host: str, allowed: tuple[str, ...]) -> bool:
    host = host.casefold().rstrip(".")
    for domain in allowed:
        if not domain:
            continue
        if host == domain:
            return True
        # FINAL-S8：后缀匹配要求白名单域为多标签（含点）——单标签如 "com" 若
        # 允许 endswith 匹配，等于放行整个 TLD；精确相等仍放行（如 "localhost"）。
        if "." in domain and host.endswith("." + domain):
            return True
    return False


def _normalise_domains(values: Any) -> tuple[str, ...]:
    if not isinstance(values, list):
        return ()
    return tuple(dict.fromkeys(str(value).casefold().strip().lstrip(".") for value in values if str(value).strip()))


def redact_url_for_audit(url: str) -> str:
    """构造写入**审计链**的脱敏 URL。

    与 :func:`omnicrawler.security.redaction.redact_url` **语义不同、勿互换**：
    本函数**整个丢弃 userinfo**（连 username 也丢）并把敏感 query 参数值换成 ``***``，
    供 append-only 审计使用；redaction 版本只把口令换成 ``<redacted>``、保留用户名，
    供日志使用。二者都叫 ``redact_url`` 时极易误用，故名以用途区分。
    """
    parts = urllib.parse.urlsplit(url)
    query = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    safe_query = urllib.parse.urlencode(
        [(key, "***" if _SENSITIVE_QUERY.search(key) else value) for key, value in query]
    )
    # ``netloc`` can itself contain credentials (``https://user:secret@host``).
    # Keep the destination useful for incident analysis while never serialising
    # userinfo to the append-only audit trail.
    host = parts.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = host
    # ★ 2026-12-02 修：这里**绝不能抛异常**。它是审计写入的前置步骤，而审计负责记录每一次出网决策；
    #   一个来自不可信页面的畸形端口（如 https://h:bad/p）会让 parts.port 抛出
    #   ValueError，而那一行落在上面的 try 之外 ⇒ 一次普通请求变成未捕获异常。
    #   保留主机与路径（足够定位来源），丢掉无法解析的端口——宁可字段缺失，不可丢审计行。
    try:
        port = parts.port
    except ValueError:
        port = None
    if port is not None:
        netloc = f"{netloc}:{port}"
    return urllib.parse.urlunsplit((parts.scheme, netloc, parts.path, safe_query, ""))


@dataclass(frozen=True, slots=True)
class NetworkCapability:
    token: str = field(repr=False)
    subject: str
    domains: tuple[str, ...]
    purposes: tuple[str, ...]
    maximum_requests: int = 0


@dataclass(frozen=True, slots=True)
class EgressSnapshot:
    requests: int
    response_bytes: int
    cost: float
    active: int
    elapsed_seconds: float


@dataclass(slots=True)
class _BodyGrant:
    limit: int
    consumed: int | None = None


class EgressBroker:
    """Single policy, budget, kill-switch and audit boundary for task networking."""

    _global_disabled = threading.Event()

    def __init__(self, config: AppConfig, *, policy: NetworkTargetPolicy | None = None) -> None:
        """Initialize the broker with policy, budgets, circuit breakers, and audit.

        Args:
            config: Fully-resolved application configuration.
            policy: Optional override network target policy.
        """
        self.config = config
        self.policy = policy or NetworkTargetPolicy(config)
        settings = config.section("egress")
        self.enabled = bool(settings.get("enabled", True))
        self.allowed_schemes = tuple(
            str(item).casefold() for item in settings.get("allowed_schemes", ["http", "https", "ws", "wss"])
        )
        self.allowed_ports = tuple(int(item) for item in settings.get("allowed_ports", []))
        self.allowed_domains = _normalise_domains(settings.get("allowed_domains", []))
        configured_credentials = _normalise_domains(settings.get("credential_domains", []))
        seed_domains = tuple(
            urllib.parse.urlsplit(str(seed)).hostname or ""
            for seed in config.section("source").get("seeds", [])
        )
        declared_service_domains: list[str] = []
        login = config.section("source").get("login", {})
        if isinstance(login, dict):
            declared_service_domains.append(urllib.parse.urlsplit(str(login.get("url", ""))).hostname or "")
        providers = config.section("ai").get("providers", {})
        if isinstance(providers, dict):
            for provider in providers.values():
                if isinstance(provider, dict):
                    declared_service_domains.append(
                        urllib.parse.urlsplit(str(provider.get("base_url", ""))).hostname or ""
                    )
        objects = config.section("storage").get("objects", {})
        if isinstance(objects, dict):
            declared_service_domains.append(
                urllib.parse.urlsplit(str(objects.get("endpoint_url", ""))).hostname or ""
            )
        self.credential_domains = configured_credentials or _normalise_domains(
            [*seed_domains, *declared_service_domains]
        )
        self.credential_purposes = tuple(
            str(item).casefold()
            for item in settings.get(
                "credential_purposes",
                ["fetch", "login", "redirect", "robots", "browser", "stream", "ai", "storage", "plugin"],
            )
        )
        self.maximum_requests = int(settings.get("maximum_requests", 0))
        self.maximum_bytes = int(settings.get("maximum_bytes", 0))
        self.maximum_concurrency = int(settings.get("maximum_concurrency", 0))
        self.maximum_runtime = float(settings.get("maximum_runtime_seconds", 0))
        self.maximum_cost = float(settings.get("maximum_cost", 0))
        self.circuit_threshold = int(settings.get("circuit_failure_threshold", 5))
        self.circuit_recovery = float(settings.get("circuit_recovery_seconds", 30))
        self.audit_enabled = bool(settings.get("audit", True))
        # P2-5：TLS 校验降级的作用域。关闭校验时只允许访问显式声明的主机——
        # 传输栈的校验开关是客户端级的，无法按请求逐主机切换，
        # 因此在出网收口处强制作用域（宁可明确不可混用，也不要看不见的全局降级）。
        _http = config.section("http")
        self._tls_scope = tls_scope.scope_of(_http)
        self._tls_scope_disabled = tls_scope.verification_disabled(_http)
        self.audit_path = config.workspace / "logs" / "egress-audit.jsonl"
        self._started = time.monotonic()
        self._requests = 0
        self._response_bytes = 0
        self._reserved_bytes = 0
        # Finite byte budgets are reserved for one request context (thread or
        # asyncio Task). The ContextVar keeps sibling coroutines distinct even
        # when they share a Python thread; the token is cleared only by its owner.
        self._byte_scope_token: ContextVar[object | None] = ContextVar(
            f"egress-byte-scope-{id(self)}", default=None)
        self._byte_hold_token: object | None = None
        self._save_budget: Callable[[dict[str, Any]], None] | None = None
        self._cost = 0.0
        self._active = 0
        self._next_concurrency_token = 0
        self._concurrency_tokens: set[int] = set()
        self._task_disabled = threading.Event()
        self._lock = threading.RLock()
        self._audit_lock = threading.Lock()
        self._audit_failures = 0
        self._capability_counts: dict[str, int] = {}
        self._circuits: dict[str, tuple[int, float]] = {}

    @classmethod
    def emergency_disconnect_all(cls) -> None:
        """Globally kill all network egress for every broker in the process."""
        cls._global_disabled.set()

    @classmethod
    def restore_global_network(cls) -> None:
        """Re-enable global egress after a previous emergency disconnect."""
        cls._global_disabled.clear()

    def bind_budget(
        self, previous: dict[str, Any] | None, save: Callable[[dict[str, Any]], None],
    ) -> None:
        """Carry a task's committed charges, including uncertain reads after a crash."""
        with self._lock:
            if self._active or self._reserved_bytes:
                raise EgressBudgetExceededError("仍有在途请求，无法切换额度")
            if previous is not None:
                if previous.get("version") != 1 or any(
                    type(previous.get(k)) is not int or previous[k] < 0 for k in ("requests", "bytes")
                ):
                    raise EgressBudgetExceededError("上次运行额度回执无效")
                self._requests = previous["requests"]
                self._response_bytes = previous["bytes"]
            elif self._save_budget is not None:
                self._requests = self._response_bytes = 0
            self._save_budget = save
            self._persist_budget()

    def _persist_budget(self) -> None:
        if self._save_budget:
            self._save_budget({"version": 1, "requests": self._requests,
                               "maximum_requests": self.maximum_requests, "maximum_bytes": self.maximum_bytes,
                               "bytes": self._response_bytes + self._reserved_bytes})

    @contextmanager
    def byte_request_scope(self, *, url: str = "") -> Iterator[object | None]:
        """Reserve finite task bytes for one complete request context.

        The scope is intentionally opt-in at transport boundaries. Nested use
        in the same context (redirects/retries) shares the hold; a sibling
        thread or asyncio task gets fail-closed TaskQuotaExhaustedError before
        any connection. Exit, including every exception path, is finally-owned.
        """
        if not self.maximum_bytes:
            yield None
            return
        current = self._byte_scope_token.get()
        with self._lock:
            if self._byte_hold_token is not None:
                if current is None or self._byte_hold_token is not current:
                    self._audit("blocked", url=url, purpose="fetch",
                                reason="网络流量预算处理中或已用尽")
                    raise TaskQuotaExhaustedError("网络流量预算处理中或已用尽")
                nested = True
                token = current
            else:
                remaining = self.maximum_bytes - self._response_bytes - self._reserved_bytes
                if remaining <= 0:
                    self._audit("blocked", url=url, purpose="fetch",
                                reason="网络流量预算处理中或已用尽")
                    raise TaskQuotaExhaustedError("网络流量预算处理中或已用尽")
                token = object()
                self._byte_hold_token = token
                nested = False
        context_token = self._byte_scope_token.set(token)
        try:
            yield token
        finally:
            self._byte_scope_token.reset(context_token)
            if not nested:
                with self._lock:
                    if self._byte_hold_token is token:
                        self._byte_hold_token = None

    def read_body(
        self, response: Any, maximum: int, *, url: str, declared: str = "", line: bool = False,
    ) -> bytes:
        """Reserve before reading. An unknown-length body cannot probe past the last byte."""
        if maximum <= 0:
            raise ResponseTooLargeError("响应读取额度已用尽")
        read = response.readline if line else response.read
        # A declared size is trustworthy only for framed, non-chunked responses.
        length = int(declared) if declared.isdigit() and not getattr(response, "chunked", False) else None
        if getattr(response, "status", 0) in (204, 304) or getattr(response, "_method", "") == "HEAD":
            length = 0
        if length is not None and length > maximum:
            raise ResponseTooLargeError("响应超过大小限制")
        with self.body_grant(maximum, length=length, url=url) as ticket:
            grant = ticket.limit
            body = bytes(read(grant))
            charge = ticket.consumed = len(body)
        if length is not None and charge < length:
            raise ConnectionError("响应提前结束，正文短于声明长度")
        if charge > grant:
            raise ResponseTooLargeError("响应超过大小限制")
        if length is None and charge == grant and not (line and body.endswith(b"\n")):
            if grant < maximum:
                raise TaskQuotaExhaustedError("网络流量预算已用尽，无法确认响应完整")
            raise ResponseTooLargeError("响应达到大小限制且无法确认完整性")
        return body

    @contextmanager
    def body_grant(self, maximum: int, *, length: int | None, url: str) -> Iterator[_BodyGrant]:
        """Reserve across blocking reads or awaits. Unknown settlement retains the grant."""
        if maximum <= 0 or (length is not None and not 0 <= length <= maximum):
            raise ResponseTooLargeError("响应超过大小限制")
        with self._lock:
            self._check_switches()
            self._check_time_and_cost()
            left = self.maximum_bytes - self._response_bytes - self._reserved_bytes if self.maximum_bytes else maximum
            if left <= 0 or (length is not None and length > left):
                raise TaskQuotaExhaustedError("网络流量预算已用尽")
            grant = min(left, maximum if length is None else length)
            self._reserved_bytes += grant
            try:
                self._persist_budget()
            except BaseException:
                self._reserved_bytes -= grant
                # The write may have committed before it reported failure.
                # Conservatively keep that allowance out of circulation.
                self._response_bytes += grant
                self._audit("body_reservation_unknown", url=url, reserved_bytes=grant)
                raise
            if self._save_budget is not None:
                try:
                    # A durable reservation can wait on storage. Recheck the
                    # gate while no reader has received the grant.
                    self._check_switches()
                    self._check_time_and_cost()
                except (EgressDisabledError, EgressBudgetExceededError) as exc:
                    self._reserved_bytes -= grant
                    try:
                        self._persist_budget()
                    except BaseException:
                        # The old receipt may still hold the whole grant.
                        self._response_bytes += grant
                        self._audit("body_refund_unknown", url=url, reserved_bytes=grant)
                        raise
                    self._audit("body_withdrawn", url=url, refunded_bytes=grant, reason=exc.code)
                    raise
        ticket = _BodyGrant(grant)
        try:
            yield ticket
        finally:
            charge = grant if ticket.consumed is None else ticket.consumed
            with self._lock:
                self._reserved_bytes -= grant
                self._response_bytes += charge
                try:
                    self._persist_budget()
                except BaseException:
                    # Do not reuse the released portion while the durable
                    # receipt may still reserve it. Never subtract any bytes
                    # actually delivered to the reader.
                    self._response_bytes += max(0, grant - charge)
                    self._audit("body_settlement_unknown", url=url, reserved_bytes=grant)
                    raise
            if ticket.consumed is None:
                self._audit("body_settlement_unknown", url=url, reserved_bytes=grant)
            else:
                self._audit("response", url=url, bytes=charge, cost=0.0)

    def disconnect_task(self) -> None:
        """Block new network requests for the current task only."""
        self._task_disabled.set()

    def reconnect_task(self) -> None:
        """Re-allow network requests for the current task."""
        self._task_disabled.clear()

    def issue_capability(
        self,
        subject: str,
        *,
        domains: list[str] | tuple[str, ...],
        purposes: list[str] | tuple[str, ...] = ("plugin",),
        maximum_requests: int = 0,
    ) -> NetworkCapability:
        """Mint a scoped capability token for a plugin or sub-component.

        Args:
            subject: Human-readable identifier of the token holder.
            domains: Allowed destination domains for this token.
            purposes: Allowed purpose tags (e.g. ``"plugin"``, ``"fetch"``).
            maximum_requests: Per-token request ceiling (0 = unlimited).

        Returns:
            An immutable :class:`NetworkCapability` token.
        """
        normalised = _normalise_domains(list(domains))
        if not subject.strip() or not normalised:
            raise ValueError("网络能力令牌必须声明主体和至少一个域名")
        if maximum_requests < 0:
            raise ValueError("maximum_requests不能为负数")
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._capability_counts[token] = 0
        return NetworkCapability(
            token=token,
            subject=subject.strip(),
            domains=normalised,
            purposes=tuple(str(item).casefold() for item in purposes),
            maximum_requests=maximum_requests,
        )

    def revoke_capability(self, capability: NetworkCapability) -> None:
        """Invalidate a previously issued capability token."""
        with self._lock:
            self._capability_counts.pop(capability.token, None)

    def _control_stopped(self) -> bool:
        # FINAL-D4：run_control.json 以 mtime 缓存——此前每次 authorize 都
        # 同步读盘+解析，高频抓取下每请求一次文件 IO。mtime 未变直接用缓存值。
        path = self.config.workspace / "run_control.json"
        try:
            mtime_ns = path.stat().st_mtime_ns
        except OSError:
            self._control_cache: tuple[int | None, bool] = (None, False)
            return False
        cached = getattr(self, "_control_cache", None)
        if cached is not None and cached[0] == mtime_ns:
            return cached[1]
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
            stopped = bool(isinstance(state, dict) and state.get("stop_requested"))
        except (OSError, json.JSONDecodeError):
            stopped = False
        cache: tuple[int | None, bool] = (mtime_ns, stopped)
        self._control_cache = cache
        return stopped

    def _check_switches(self) -> None:
        if not self.enabled or self._global_disabled.is_set():
            raise EgressDisabledError("网络出口已关闭")
        if self._control_stopped():
            raise TaskStoppedError("任务已停止，禁止产生新的网络请求")
        if self._task_disabled.is_set():
            raise TaskStoppedError("网络出口已关闭")

    @property
    def runtime_deadline(self) -> float | None:
        """Absolute time.monotonic() network deadline; None means no limit."""
        return self._started + self.maximum_runtime if self.maximum_runtime else None

    def _check_runtime(self) -> None:
        deadline = self.runtime_deadline
        if deadline is not None and time.monotonic() >= deadline:
            raise _RuntimeExpiredError()

    def _check_time_and_cost(self) -> None:
        self._check_runtime()
        if self.maximum_cost and self._cost >= self.maximum_cost:
            raise EgressBudgetExceededError("网络费用预算已用尽")

    def _check_circuit(self, host: str) -> None:
        failures, open_until = self._circuits.get(host, (0, 0.0))
        if open_until > time.monotonic():
            raise EgressBudgetExceededError(f"目标{host}的网络熔断器处于打开状态")
        if open_until:
            self._circuits[host] = (max(0, failures - 1), 0.0)

    def authorize(
        self,
        url: str,
        *,
        purpose: str = "fetch",
        headers: Mapping[str, str] | None = None,
        capability: NetworkCapability | None = None,
        count_request: bool = True,
        _before_handoff: Callable[[], object] | None = None,
    ) -> tuple[str, ...]:
        """Validate a URL against all egress policies and budgets.

        Checks the global/task kill-switches, scheme/port/domain allow-lists,
        the network target policy, credential-scoping rules, per-host circuit
        breakers, runtime/byte/request/cost budgets, and capability-token
        scope before counting the request.

        Args:
            url: The URL to authorize.
            purpose: Purpose tag (e.g. ``"fetch"``, ``"browser"``).
            headers: Request headers, used for credential-scope checks.
            capability: Optional capability token constraining domains/purposes.
            count_request: Increment the global request counter.
            _before_handoff: Internal, side-effect-free read cutoff checked
                after storage and before the caller receives authorization.

        Returns:
            Approved resolved addresses from the network target policy.

        Raises:
            EgressDisabledError: Kill-switch active or scheme/port/domain blocked.
            CredentialScopeError: Credentials would leak to an unapproved host.
            EgressBudgetExceededError: A budget ceiling was reached.
        """
        purpose = purpose.casefold()
        try:
            self._check_switches()
            parts = urllib.parse.urlsplit(url)
            scheme = parts.scheme.casefold()
            host = (parts.hostname or "").casefold()
            if scheme not in self.allowed_schemes or not host:
                raise EgressDisabledError(f"网络协议或目标无效: {scheme or '(empty)'}")
            # ★ 2026-12-02 修：畸形端口不能以**裸 ValueError** 冒出去。下面的
            #   ``except (PermissionError, ValueError)`` 会先记一条 blocked 审计再原样 raise，
            #   而调用方只认网络策略异常（``PolicyBlockedError`` 系）—— 于是一次「端口不合法」
            #   会变成一个没人识别的类型。统一成 ``EgressDisabledError``（它就是为这类
            #   「这个目标不允许」而存在的），并且走同一条 blocked 审计。
            try:
                port = parts.port or (443 if scheme in {"https", "wss"} else 80)
            except ValueError as exc:
                raise EgressDisabledError(f"目标地址端口不合法: {url}") from exc
            if self.allowed_ports and port not in self.allowed_ports:
                raise EgressDisabledError(f"端口未获批准: {port}")
            if self.allowed_domains and not _domain_matches(host, self.allowed_domains):
                raise EgressDisabledError(f"域名未获批准: {host}")
            if self._tls_scope_disabled and not tls_scope.allows_unverified(host, self._tls_scope):
                raise PolicyBlockedError(
                    f"TLS 校验已关闭（http.verify_tls=false），而 {host} 不在 http.tls_insecure_domains 内；"
                    "请设回 http.verify_tls=true，或把该主机加入该名单"
                )
            network_url = urllib.parse.urlunsplit(
                ("https" if scheme == "wss" else "http" if scheme == "ws" else scheme, parts.netloc, parts.path, parts.query, "")
            )
            if count_request:
                with self._lock:
                    self._check_time_and_cost()
                    if self.maximum_requests and self._requests >= self.maximum_requests:
                        raise TaskQuotaExhaustedError("网络请求预算已用尽")
                    if self.maximum_bytes and self._response_bytes + self._reserved_bytes >= self.maximum_bytes:
                        raise TaskQuotaExhaustedError("网络流量预算已用尽")
            self.policy.require(network_url)
        except (PermissionError, ValueError) as exc:
            self._audit("blocked", url=url, purpose=purpose, reason=str(exc)[:300])
            raise

        credential_headers = sorted(key for key in (headers or {}) if _SENSITIVE_HEADER.match(key))
        if credential_headers and (
            purpose not in self.credential_purposes
            or not self.credential_domains
            or not _domain_matches(host, self.credential_domains)
        ):
            # B01-012：凭据越权是最值得留痕的事件——补审计，避免"挡住了却查不到"。
            self._audit("blocked", url=url, purpose=purpose, reason=f"凭据不能发送到{host}用于{purpose}")
            raise CredentialScopeError(f"凭据不能发送到{host}用于{purpose}")

        # Address approval can block or fail. Finish it before charging;
        # revalidate the stop signal after the lookup, not only before it.
        addresses = self.policy.approved_addresses(host, port)
        with self._lock:
            self._check_switches()
            self._check_time_and_cost()
            self._check_circuit(host)
            subject = "core"
            capability_used = 0
            if capability is not None:
                if capability.token not in self._capability_counts:
                    self._audit("blocked", url=url, purpose=purpose, reason="网络能力令牌无效或已撤销")
                    raise EgressDisabledError("网络能力令牌无效或已撤销")
                if not _domain_matches(host, capability.domains) or purpose not in capability.purposes:
                    self._audit("blocked", url=url, purpose=purpose, reason="网络能力令牌不允许该域名或用途")
                    raise EgressDisabledError("网络能力令牌不允许该域名或用途")
                capability_used = self._capability_counts[capability.token]
                if capability.maximum_requests and capability_used >= capability.maximum_requests:
                    # B01-012：预算超限补审计
                    self._audit("blocked", url=url, purpose=purpose, reason="网络能力令牌请求预算已用尽")
                    raise EgressBudgetExceededError("网络能力令牌请求预算已用尽")
                subject = capability.subject
            if count_request:
                if self.maximum_bytes and self._response_bytes + self._reserved_bytes >= self.maximum_bytes:
                    self._audit("blocked", url=url, purpose=purpose, reason="网络流量预算已用尽")
                    raise TaskQuotaExhaustedError("网络流量预算已用尽")
                if self.maximum_requests and self._requests >= self.maximum_requests:
                    # B01-012：预算超限补审计
                    self._audit("blocked", url=url, purpose=purpose, reason="网络请求预算已用尽")
                    raise TaskQuotaExhaustedError("网络请求预算已用尽")
                self._requests += 1
                self._persist_budget()
            self._audit(
                "authorized",
                url=url,
                purpose=purpose,
                subject=subject,
                credential_headers=credential_headers,
            )
            self._check_handoff(url, purpose, count_request, _before_handoff)
            if count_request and capability is not None:
                self._capability_counts[capability.token] = capability_used + 1
                _bound_fifo(self._capability_counts, _CAPABILITY_MAX_TOKENS)
        return addresses

    def _check_handoff(
        self, url: str, purpose: str, charged: bool, before_handoff: Callable[[], object] | None = None,
    ) -> None:
        """Under the budget lock, undo only an authorization never returned to a caller."""
        try:
            # The checkpoint and audit above may both have waited on disk.
            self._check_switches()
            self._check_time_and_cost()
        except (EgressDisabledError, EgressBudgetExceededError) as exc:
            self._withdraw_request(url, purpose, charged, exc.code)
            raise
        if before_handoff is not None:
            try:
                before_handoff()
            except Exception as exc:
                self._withdraw_request(url, purpose, charged, type(exc).__name__)
                raise

    def _withdraw_request(self, url: str, purpose: str, charged: bool, reason: str) -> None:
        if charged:
            self._requests -= 1
            try:
                self._persist_budget()
            except BaseException:
                # Unknown persistence is not a reusable slot.
                self._requests += 1
                self._audit("request_refund_unknown", url=url, purpose=purpose)
                raise
        self._audit("request_withdrawn", url=url, purpose=purpose, refunded=charged, reason=reason)

    def require_request_headroom(self, url: str, *, purpose: str) -> None:
        """Reject exhausted outer budgets without DNS, launching, or taking a grant."""
        with self._lock:
            self._check_switches()
            try:
                self._check_time_and_cost()
            except _RuntimeExpiredError as exc:
                raise TaskQuotaExhaustedError(str(exc)) from exc
            if self.maximum_requests and self._requests >= self.maximum_requests:
                self._audit("blocked", url=url, purpose=purpose, reason="网络请求预算已用尽")
                raise TaskQuotaExhaustedError("网络请求预算已用尽")
            if self.maximum_bytes and self._response_bytes + self._reserved_bytes >= self.maximum_bytes:
                self._audit("blocked", url=url, purpose=purpose, reason="网络流量预算已用尽")
                raise TaskQuotaExhaustedError("网络流量预算已用尽")

    def acquire_concurrency_slot(self, url: str = "", *, purpose: str = "fetch") -> int:
        """Reserve one active slot and return its unique ownership token."""
        with self._lock:
            self._check_switches()
            try:
                self._check_time_and_cost()
            except _RuntimeExpiredError as exc:
                raise TaskQuotaExhaustedError(str(exc)) from exc
            if self.maximum_concurrency and self._active >= self.maximum_concurrency:
                self._audit("blocked", url=url, purpose=purpose, reason="网络并发预算已用尽")
                raise EgressBudgetExceededError("网络并发预算已用尽")
            self._next_concurrency_token += 1
            token = self._next_concurrency_token
            self._concurrency_tokens.add(token)
            self._active += 1
            return token

    def release_concurrency_slot(self, token: int) -> None:
        """Release the exact driver-owned slot; duplicate or foreign tokens are errors."""
        with self._lock:
            if token not in self._concurrency_tokens:
                raise ValueError("无效或已释放的网络并发租约")
            self._concurrency_tokens.remove(token)
            self._active = max(0, self._active - 1)

    @contextmanager
    def request(
        self,
        url: str,
        *,
        purpose: str = "fetch",
        headers: Mapping[str, str] | None = None,
        capability: NetworkCapability | None = None,
        count_request: bool = True,
        read_only: bool = False,
        _before_handoff: Callable[[], object] | None = None,
    ) -> Iterator[None]:
        """Context manager that enforces concurrency budget around ``authorize``.

        Acquires a concurrency slot, calls :meth:`authorize`, yields, and
        always releases the slot in ``finally``.

        Args:
            url: The URL to authorize.
            purpose: Purpose tag forwarded to :meth:`authorize`.
            headers: Request headers forwarded to :meth:`authorize`.
            capability: Optional capability token forwarded to :meth:`authorize`.
            count_request: Whether to increment the request counter.
            read_only: Reject late read results as resumable quota stops. Never
                opt side-effecting calls into replay after an uncertain response.
            _before_handoff: Internal, side-effect-free per-read cutoff.

        Yields:
            ``None`` — control returns to the caller inside the policy boundary.
        """
        with self._lock:
            self._check_switches()
            if self.maximum_concurrency and self._active >= self.maximum_concurrency:
                raise EgressBudgetExceededError("网络并发预算已用尽")
            self._active += 1
        try:
            self.authorize(
                url,
                purpose=purpose,
                headers=headers,
                capability=capability,
                count_request=count_request,
                _before_handoff=_before_handoff,
            )
            yield
            if read_only:
                # The broker has already accounted for any body consumed. This
                # rejects a late result, not the transport or its prior charge.
                self._check_switches()
                self._check_runtime()
        except _RuntimeExpiredError as exc:
            if not read_only:
                raise
            self._check_switches()
            self._audit("read_deadline_exceeded", url=url, purpose=purpose)
            raise TaskQuotaExhaustedError(str(exc)) from exc
        finally:
            with self._lock:
                self._active = max(0, self._active - 1)

    def record_response(self, size: int, *, cost: float = 0.0, url: str = "") -> None:
        """Account for response bytes and optional cost against the budget.

        Args:
            size: Response body size in bytes.
            cost: Monetary cost to accumulate (default 0).
            url: Source URL, used for the audit record.

        Raises:
            EgressBudgetExceededError: Byte or cost ceiling exceeded.
        """
        if size < 0 or cost < 0:
            raise ValueError("响应大小和费用不能为负数")
        with self._lock:
            next_bytes = self._response_bytes + size
            next_cost = self._cost + cost
            if self.maximum_bytes and next_bytes + self._reserved_bytes > self.maximum_bytes:
                raise EgressBudgetExceededError("网络流量预算已用尽")
            if self.maximum_cost and next_cost > self.maximum_cost:
                raise EgressBudgetExceededError("网络费用预算已用尽")
            self._response_bytes = next_bytes
            self._persist_budget()
            self._cost = next_cost
        self._audit("response", url=url, bytes=size, cost=cost)

    def record_shared_hit(self, url: str, size: int) -> None:
        """Charge a logical response delivered from another task's shared GET.

        The physical request was already audited by the holder. This preserves each
        subscriber's own request/byte budget and audit coverage without adding a
        second network request. A zero ceiling keeps its existing unlimited meaning."""
        if size < 0:
            raise ValueError("响应大小不能为负数")
        with self._lock:
            self._check_switches()
            self._check_time_and_cost()
            if self.maximum_requests and self._requests >= self.maximum_requests:
                raise TaskQuotaExhaustedError("网络请求预算已用尽")
            if self.maximum_bytes and self._response_bytes + self._reserved_bytes + size > self.maximum_bytes:
                raise EgressBudgetExceededError("网络流量预算已用尽")
            self._requests += 1
            self._response_bytes += size
            try:
                self._persist_budget()
            except BaseException:
                self._requests -= 1
                self._response_bytes -= size
                raise
        self._audit("shared_fetch_hit", url=url, bytes=size)

    def record_success(self, url: str) -> None:
        """Clear the circuit-breaker failure count for the URL's host."""
        host = (urllib.parse.urlsplit(url).hostname or "").casefold()
        if not host:
            return
        with self._lock:
            self._circuits.pop(host, None)
        self._audit("circuit_success", url=url)

    def record_failure(self, url: str, *, retryable: bool = True, error: str = "") -> None:
        """Record a retryable failure and possibly open the circuit breaker.

        Args:
            url: The URL that failed.
            retryable: When ``False``, the failure is ignored.
            error: Short error description for the audit log.
        """
        if not retryable:
            return
        host = (urllib.parse.urlsplit(url).hostname or "").casefold()
        if not host:
            return
        with self._lock:
            failures, _open_until = self._circuits.get(host, (0, 0.0))
            failures += 1
            open_until = (
                time.monotonic() + self.circuit_recovery
                if failures >= self.circuit_threshold
                else 0.0
            )
            self._circuits[host] = (failures, open_until)
            _bound_fifo(self._circuits, _CIRCUIT_MAX_HOSTS)
        self._audit(
            "circuit_failure",
            url=url,
            failures=failures,
            open=bool(open_until),
            error=error[:300],
        )

    def record_robots_issue(self, kind: str, url: str, *, detail: str, allowed: bool) -> None:
        """A-P2-7：记录 robots.txt 加载失败的分类诊断事件（DNS / 超时 / HTTP / 解析 / 其它）。

        与熔断器、响应计数解耦；仅写审计证据链，不改变 robots fail_closed 语义。
        """
        self._audit(
            "robots_issue",
            url=url,
            kind=kind,
            detail=detail[:300],
            allowed=bool(allowed),
        )

    @contextmanager
    def sdk_request(
        self,
        endpoint: str,
        *,
        transport: str,
        headers: Mapping[str, str] | None = None,
    ) -> Iterator[None]:
        """Wrap an external SDK whose socket cannot be DNS-pinned by urllib handlers.

        The endpoint, budget, stop switch and credentials are checked before the SDK
        call. The audit record explicitly marks the remaining SDK transport boundary.
        """

        self._audit(
            "sdk_transport_boundary",
            url=endpoint,
            transport=transport,
            limitation="sdk_controls_final_socket",
        )
        try:
            with self.request(endpoint, purpose="storage", headers=headers):
                yield
        except PermissionError:
            raise
        except Exception as exc:
            self.record_failure(endpoint, error=str(exc))
            raise
        else:
            self.record_success(endpoint)

    def snapshot(self) -> EgressSnapshot:
        """Return a point-in-time view of cumulative egress counters."""
        with self._lock:
            return EgressSnapshot(
                self._requests,
                self._response_bytes,
                self._cost,
                self._active,
                time.monotonic() - self._started,
            )

    def audit_status(self) -> dict[str, Any]:
        """Expose audit delivery health without making crawl availability depend on it.

        Audit files can be unavailable on a full or read-only workspace.  The
        broker must keep enforcing network policy in that situation, while the
        caller still needs an explicit, machine-readable signal that evidence
        collection was incomplete.
        """
        with self._audit_lock:
            return {
                "enabled": self.audit_enabled,
                "path": str(self.audit_path),
                "write_failures": self._audit_failures,
            }

    #: 出网审计单文件上限（字节）；超过轮转成 ``.1``。
    #:
    #: ★ 2026-11-29：此前与审计链同一个问题 —— **没有任何上限**。出网审计是
    #: 每条请求一条记录，一次大采集就能写出几十 MB。20 MB 约等于数万条请求，
    #: 足够事后追溯，又不会让磁盘吃满。
    AUDIT_MAX_BYTES = 20 * 1024 * 1024

    def _rotate_audit_if_needed(self, incoming: int) -> None:
        """超过上限时把当前审计文件轮转成 `.1``（只保留一代）。

        轮转失败**不阻断审计写入**：宁可文件长大，也不要丢审计记录 ——
        与下面 ``OSError`` 分支同一个取舍。
        """
        try:
            if self.audit_path.stat().st_size + incoming <= self.AUDIT_MAX_BYTES:
                return
            self.audit_path.replace(self.audit_path.with_suffix(self.audit_path.suffix + ".1"))
        except OSError:
            return

    def _audit(self, event: str, *, url: str = "", **details: Any) -> None:
        if not self.audit_enabled:
            return
        record = {"timestamp": utcnow(), "event": event, "url": redact_url_for_audit(url), **details}
        rendered = json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
        try:
            self.audit_path.parent.mkdir(parents=True, exist_ok=True)
            with self._audit_lock:
                self._rotate_audit_if_needed(len(rendered))
                with self.audit_path.open("a", encoding="utf-8") as handle:
                    handle.write(rendered)
        except OSError as exc:
            # Network policy and budget enforcement are independent of a local
            # audit sink.  Failing closed here would turn a full log disk into a
            # hidden availability failure after request accounting has begun.
            with self._audit_lock:
                self._audit_failures += 1
            LOGGER.warning("Unable to append egress audit event: %s", exc)
