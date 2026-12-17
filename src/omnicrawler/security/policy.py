from __future__ import annotations

import asyncio
import email.utils
import ipaddress
import logging
import math
import re
import socket
import threading
import time
import urllib.error
import urllib.request
import urllib.robotparser
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from ..core.bounded_io import read_bounded
from ..core.config import AppConfig, require_verified_robots
from ..core.errors import PolicyBlockedError, ResponseTooLargeError, TaskQuotaExhaustedError, TaskStoppedError
from ..fetching.sync_deadline import (
    ReadDeadline,
    check_read_deadline,
    classify_deadline,
    use_read_deadline,
)
from .robots_signals import (
    RobotsSignals,
    header_items,
    signals_from_headers,
    signals_from_robots_text,
)
from .robots_specificity import ConservativeRobots

LOGGER = logging.getLogger(__name__)


#: URL 里的 userinfo（`scheme://user:pass@host` 那一段）。
_USERINFO = re.compile(r"(?P<scheme>[a-zA-Z][a-zA-Z0-9+.-]*://)(?P<userinfo>[^/\s@]+@)")


def _redact_exception_text(text: str) -> str:
    """把异常消息里可能出现的**凭据**换掉。

    ★ 2026-12-03（实测）：主机部分在日志里早已脱敏（`https://alice:<redacted>@host`），
    但 `detail` 直接拿了 `str(exc)` —— 而异常消息里常带着原始 URL 的一段。实测：

        InvalidURL: nonnumeric port: 'tok_ABCDEF123456'

    这一行同时进了 **WARNING 日志** 和 **审计事件**（后者是 append-only）。
    判据：审计记录里不得出现凭据 —— 能定位来源就够了，不需要密码。
    """
    # userinfo：整段丢掉（与 `redact_url_for_audit` 同一取舍：连用户名也不留）。
    text = _USERINFO.sub(lambda m: m.group("scheme") + "<redacted>@", text)
    # ★ 带 scheme 的形式挡不住**真实形态**。实测异常消息长这样：
    #
    #     InvalidURL: nonnumeric port: 'tok_ABCDEF123456@nonexistent.invalid'
    #
    # —— 没有 `scheme://` 前缀，凭据裸落在引号里。所以还得挡「不带 scheme 的 userinfo」：
    # 只要看到 `密码@主机` 这种形状（`@` 前面是一串不含空白/引号的字符），
    # 就把 `@` 前面那一段换掉。
    text = re.sub(r"(?<![\w/:])[^\s\x22\x27<>@/]+@(?=[\w.-]+)", "<redacted>@", text)
    # 常见凭据字段：`token=...` / `api_key=...` / `password=...` 这类形式。
    return re.sub(
        r"(?i)\b(token|api[_-]?key|password|passwd|secret|authorization)\b\s*[=:]\s*\S+",
        r"\1=<redacted>",
        text,
    )


def classify_robots_error(exc: Exception) -> tuple[str, str]:
    """A-P2-7：把 robots.txt 加载异常拆成可诊断的错误类型。

    返回 ``(kind, detail)``；kind ∈ ``dns / timeout / http / too_large / parse / other``。
    分类只用于诊断日志与审计事件，**不改变** ``fail_closed`` 放行/拒绝语义。
    """
    if isinstance(exc, urllib.error.HTTPError):
        return "http", f"HTTP {exc.code}"
    reason = getattr(exc, "reason", exc)
    if isinstance(exc, socket.gaierror) or isinstance(reason, socket.gaierror):
        return "dns", _redact_exception_text(f"DNS 解析失败: {reason}")
    if isinstance(exc, (socket.timeout, TimeoutError)) or isinstance(reason, (socket.timeout, TimeoutError)):
        return "timeout", _redact_exception_text(f"请求超时: {reason}")
    if isinstance(exc, ResponseTooLargeError):
        return "too_large", _redact_exception_text(str(exc))
    if isinstance(exc, ValueError):
        return "parse", _redact_exception_text(f"robots.txt 解析失败: {exc}")
    return "other", _redact_exception_text(f"{type(exc).__name__}: {exc}")


# ── A-P3-1：无界内存表容量上限（FIFO 淘汰最旧条目），防止海量域名 / 循环键撑大堆。 ──
_DNS_CACHE_MAX_HOSTS = 512
_HOST_RATE_MAX_HOSTS = 1024

#: robots `Crawl-delay` 的**默认**上限（秒）。真实站点偶有写成 3600 的，
#: 照抄会让一次采集停摆一小时 —— 那是「严格到不可用」，与安全无关。
#:
#: ★ 2026-12-04：可经 `http.crawl_delay_cap_seconds` 覆盖。写死常量的问题是
#:   「维护者想放宽只能改代码」，而这是策略决定、不是实现细节。
DEFAULT_MAX_CRAWL_DELAY_SECONDS = 60.0
_ROBOTS_CACHE_MAX_ORIGINS = 512

#: robots.txt 里 `Crawl-delay` 的一行（**自己扫，不依赖标准库**）。
#:
#: ★ 2026-12-05 实测缺陷（stdlib `urllib/robotparser.py`）：
#:
#:     elif line[0] == "crawl-delay":
#:         if line[1].strip().isdigit():
#:             entry.delay = int(line[1])
#:
#:   `isdigit()` 对**小数**返回 False ⇒ `Crawl-delay: 0.5` / `2.5` 被**静默丢弃**，
#:   `parser.crawl_delay()` 返回 `None` ⇒ 本类旧实现直接 `pop` 掉、**不告警**，
#:   抓取于是按用户 `delay_seconds` 全速跑 —— 最容易导致封禁的一项恰好失效，
#:   而且没有任何日志。
#:
#: 判据：**标准库能解析的我们照旧交叉校验，不能解析的我们自己读**。
#: 数值形态放宽到 `[0-9]*\.?[0-9]+`（整数与小数都认）。
#:
#: ★ 必须**锚到行尾**（`\s*$`）：只做前缀匹配时 `Crawl-delay: 1.2.3` 会匹配出 `1.2`、
#:   `1e3` 会匹配出 `1` —— 畸形声明被**悄悄截成一个看起来合法的值**，
#:   比读不到更糟（用户以为站点说的是 1.2 秒）。畸形一律按"没声明"处理，不猜。
_CRAWL_DELAY_LINE = re.compile(r"(?i)^\s*crawl-delay\s*:\s*([0-9]*\.?[0-9]+)\s*$")

#: robots.txt 里 `Sitemap:` 的一行（标准库已解析 `parser.sitemaps`，但全仓零读取）。
_SITEMAP_LINE = re.compile(r"(?i)^\s*sitemap\s*:\s*(\S+)")

#: robots.txt 里 `Request-rate:` 的一行（标准库已解析 `entry.req_rate`，同样零读取）。
#: 形态是 `requests/seconds`；两条都必须是数字才算有效声明。
#: ★ 同样**锚到行尾**：标准库对 `1/10/100` 会拒绝（它按 `/` 切分后要求恰好两段），
#: 前缀匹配却会读出 `(1, 10)` —— 畸形声明被悄悄截成合法值。
_REQUEST_RATE_LINE = re.compile(r"(?i)^\s*request-rate\s*:\s*([0-9]+)\s*/\s*([0-9]+)\s*$")

#: 站点声明的 `Crawl-delay` / `Request-rate` 落在合理区间之外的判定边界。
#:
#: `Request-rate: 1/3600` 是真实存在的写法（"一小时一次"），但照抄会让一次采集
#: 停摆一小时 —— 与 `Crawl-delay: 3600` 是同一件事，统一走 `crawl_delay_cap_seconds`。
#: 这里只做**语法**判定（两条都必须是数字），语义上限交给同一个上限键，
#: 免得两套上限各说各话。

#: 站点写 `max-age=0`（或 `Expires` 已过去）时，缓存有效期的**下限**（秒）。
#:
#: ★ 为什么需要下限：`allowed()` 是每页都调的判定入口。若 `max-age=0` 真的做到
#:   "每次都重抓 robots"，一个 1000 页的任务会变成 1000 次 robots 请求 ——
#:   那是我们自己把对方打疼，与"尊重站点"背道而驰。
#:
#: 判据：下限取 `min(配置 TTL, 本常量)`，所以**永不超过用户配置的 TTL**
#: （配置写 0 仍然是"不缓存"）。语义是"最多 5 秒的过期窗口"。
_MIN_REVALIDATION_SECONDS = 5.0


def _header_value(headers: list[tuple[str, str]], name: str) -> str:
    """从摊平的响应头里按名字取值（大小写不敏感）；缺失返回空串。"""
    wanted = name.strip().lower()
    for key, value in headers:
        if key.strip().lower() == wanted:
            return str(value or "").strip()
    return ""


class _RobotsGroup:
    """robots.txt 的一个 User-agent 分组（行扫描用）。

    标准库的 `Entry` 只保留整数 `delay`（小数被 `isdigit()` 丢掉），所以这里
    保留**原始声明文本**，由调用方决定怎么转。
    """

    __slots__ = ("useragents", "delay_text", "rate_text")

    def __init__(self) -> None:
        self.useragents: list[str] = []
        self.delay_text: str | None = None
        self.rate_text: str | None = None

    def applies_to(self, user_agent: str) -> bool:
        """与 `urllib.robotparser.Entry.applies_to` **同一判据**（含 `agent in useragent`）。"""
        name = user_agent.split("/", 1)[0].lower()
        for agent in self.useragents:
            if agent == "*":
                return True
            if agent.lower() in name:
                return True
        return False


def _scan_groups(text: str) -> list[_RobotsGroup]:
    """按行扫出 robots.txt 的分组，**只提取 `Crawl-delay` 的原始文本**。

    状态机与标准库 `RobotFileParser.parse` 一致（`state` 0/1/2、空行收组），
    差别只在 `crawl-delay` 一支：标准库在这里用 `isdigit()` 把小数丢掉，
    我们原样留下。
    """
    groups: list[_RobotsGroup] = []
    state = 0
    group = _RobotsGroup()
    for raw in str(text or "").splitlines():
        if not raw:
            if state == 2:
                groups.append(group)
            # ★ state == 1（只有 User-agent、没有任何规则行）时标准库**丢弃**这一组
            #   （`RobotFileParser.parse` 只在 state == 2 时 `_add_entry`）。
            #   照抄这一点：否则「只有 UA 行的空组」会被我们当成"该 UA 没有声明"，
            #   而标准库会继续往下一个默认组找 —— 两边读数不一致。
            if state in {1, 2}:
                group = _RobotsGroup()
                state = 0
            continue
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        key, separator, value = line.partition(":")
        if not separator:
            continue
        name = key.strip().lower()
        payload = value.strip()
        if name == "user-agent":
            if state == 2:
                groups.append(group)
                group = _RobotsGroup()
            group.useragents.append(payload)
            state = 1
        elif name in {"disallow", "allow", "crawl-delay", "request-rate"}:
            if state == 0:
                # 标准库同样忽略「不属于任何分组」的规则行。
                continue
            if name == "crawl-delay":
                group.delay_text = payload
            elif name == "request-rate":
                group.rate_text = payload
            state = 2
        # `sitemap` 与 User-agent 无关（sitemaps.org 明确说放在哪都行），不改变状态。
    if state == 2:
        groups.append(group)
    return groups


def _scan_crawl_delay(text: str, user_agent: str) -> float | None:
    """按行扫出**本仓 UA 对应**的 `Crawl-delay`，小数与整数都认。

    ★ 为什么必须自己扫：标准库 `robotparser.py` 是
    `if line[1].strip().isdigit(): entry.delay = int(line[1])` ——
    `Crawl-delay: 0.5` 的 `isdigit()` 为 False ⇒ 整条声明被**静默丢弃**，
    `crawl_delay()` 返回 `None`。而 `None` 在旧实现里等于"站点没声明"，
    于是抓取按用户配置全速跑，**最容易导致封禁的一项恰好失效，且无任何日志**。

    分组选择与标准库 `crawl_delay()` 一致：先按顺序找第一个**非默认组**且
    适用于本 UA 的；没有再退到第一个含 `*` 的默认组。
    """
    groups = _scan_groups(text)
    if not groups:
        return None
    candidates = [item for item in groups if "*" not in item.useragents]
    defaults = [item for item in groups if "*" in item.useragents]
    for item in [*candidates, *defaults[:1]]:
        if not item.applies_to(user_agent):
            continue
        if item.delay_text is None:
            return None
        match = _CRAWL_DELAY_LINE.match(f"crawl-delay: {item.delay_text}")
        if match is None:
            return None
        try:
            seconds = float(match.group(1))
        except ValueError:  # pragma: no cover - 正则已保证是数字形态
            return None
        return seconds if math.isfinite(seconds) else None
    return None


def _scan_request_rate(text: str, user_agent: str) -> tuple[int, int] | None:
    """按行扫出**本仓 UA 对应**的 `Request-rate: requests/seconds`。

    ★ 与 `Crawl-delay` 同一纪律（标准库解析了但只认 `isdigit` 形态）。
    分组选择顺序与 `_scan_crawl_delay` 一致：先非默认组，再第一个默认组。
    """
    groups = _scan_groups(text)
    if not groups:
        return None
    candidates = [item for item in groups if "*" not in item.useragents]
    defaults = [item for item in groups if "*" in item.useragents]
    for item in [*candidates, *defaults[:1]]:
        if not item.applies_to(user_agent):
            continue
        if item.rate_text is None:
            return None
        match = _REQUEST_RATE_LINE.match(f"request-rate: {item.rate_text}")
        if match is None:
            return None
        requests, seconds = int(match.group(1)), int(match.group(2))
        if requests <= 0 or seconds <= 0:
            return None
        return requests, seconds
    return None


def _scan_sitemaps(text: str) -> tuple[str, ...]:
    """按行扫出 `Sitemap:` 声明（与 User-agent 分组无关）。

    标准库已经收集了 `parser.sitemaps`；这里再扫一遍是为了兜住它**漏掉的形态**
    （例如 `Sitemap:` 后带多余空白或注释）。两者在 `_record_sitemaps` 里合并去重。
    """
    found: list[str] = []
    for raw in str(text or "").splitlines():
        line = raw.split("#", 1)[0].strip()
        match = _SITEMAP_LINE.match(line)
        if match is None:
            continue
        value = match.group(1).strip()
        if value and value not in found:
            found.append(value)
    return tuple(found)


def _parse_crawl_delay_cap(value: Any) -> float | None:
    """解析 `http.crawl_delay_cap_seconds`；`None` 表示不设上限。

    判据：
    * 缺省 / `None` ⇒ 默认 60 秒（`DEFAULT_MAX_CRAWL_DELAY_SECONDS`）；
    * `0` 或负数 ⇒ **不设上限**（维护者显式要求完全照抄站点声明）；
    * 非数字 ⇒ 回落到默认值（配置错误不该让抓取失去保护）。
    """
    if value is None:
        return DEFAULT_MAX_CRAWL_DELAY_SECONDS
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return DEFAULT_MAX_CRAWL_DELAY_SECONDS
    if not math.isfinite(seconds) or seconds <= 0:
        return None
    return seconds


def _bound_fifo(table: dict[Any, Any], capacity: int) -> None:
    """在持锁状态下把 ``table`` 压到 ``capacity`` 以内，FIFO 淘汰最旧插入条目。"""
    while len(table) > capacity:
        oldest = next(iter(table), None)
        if oldest is None:
            break
        table.pop(oldest, None)


def is_private_target(url: str) -> bool:
    host = (urlsplit(url).hostname or "").strip("[]").lower()
    if host in {"localhost", "localhost.localdomain"} or host.endswith(".localhost"):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return bool(
        address.is_private or address.is_loopback or address.is_link_local
        or address.is_reserved or address.is_multicast or address.is_unspecified
    )


def is_disallowed_address(value: str) -> bool:
    try:
        address = ipaddress.ip_address(value.split("%", 1)[0])
    except ValueError:
        return True
    return bool(
        address.is_private or address.is_loopback or address.is_link_local
        or address.is_reserved or address.is_multicast or address.is_unspecified
    )


class NetworkTargetPolicy:
    """Validates literal and DNS-resolved targets before a network hop."""

    def __init__(self, config: AppConfig) -> None:
        http = config.section("http")
        self.allow_private = bool(http.get("allow_private_network", False))
        self.resolve_dns = bool(http.get("resolve_dns", True))
        self.fail_closed = bool(http.get("dns_fail_closed", True))
        self.ttl = max(0.0, float(http.get("dns_cache_ttl_seconds", 60)))
        self._cache: dict[tuple[str, int], tuple[float, tuple[str, ...]]] = {}
        self._lock = threading.Lock()

    def addresses(self, host: str, port: int) -> tuple[str, ...]:
        key = (host.casefold(), port)
        now = time.monotonic()
        with self._lock:
            cached = self._cache.get(key)
            if cached and cached[0] > now:
                return cached[1]
        try:
            values = tuple(dict.fromkeys(
                str(item[4][0]) for item in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            ))
        except socket.gaierror as exc:
            if self.fail_closed:
                raise PolicyBlockedError(f"DNS解析失败，已按安全策略阻止访问: {host}: {exc}") from exc
            return ()
        with self._lock:
            self._cache[key] = (now + self.ttl, values)
            _bound_fifo(self._cache, _DNS_CACHE_MAX_HOSTS)
        return values

    def approved_addresses(self, host: str, port: int) -> tuple[str, ...]:
        """Resolve once, reject unsafe answers, and return addresses safe to connect to.

        Callers must establish the socket with one of the returned address literals.
        Resolving the hostname again in the transport would reintroduce a DNS-rebinding
        time-of-check/time-of-use gap.
        """

        if not self.resolve_dns:
            return (host,)
        values = self.addresses(host, port)
        if not values:
            if self.fail_closed:
                raise PolicyBlockedError(f"DNS解析未返回可用地址: {host}")
            return (host,)
        if not self.allow_private:
            blocked = [value for value in values if is_disallowed_address(value)]
            if blocked:
                raise PolicyBlockedError(f"域名解析到内网或保留地址: {', '.join(blocked)}")
        return values

    def allowed(self, url: str) -> tuple[bool, str]:
        parts = urlsplit(url)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            return False, "仅允许HTTP/HTTPS地址"
        if not self.allow_private and is_private_target(url):
            return False, "默认禁止访问本机、内网或保留地址"
        # ★ 2026-12-02 修：「端口形式」不合法时 ``parts.port`` 会抛 ValueError。这里是**出网策略
        #   门禁**，判据是「这个地址允不允许」，畸形端口属于「不允许」，对应 ``(False, 原因)``。
        #   让它抛出去会把一次策略判定变成未捕获异常，而调用方（``_fetch.py`` 的 scope 检查）
        #   只在 ``allowed`` 为 False 时才会给出可读原因。
        try:
            port = parts.port or (443 if parts.scheme == "https" else 80)
        except ValueError:
            return False, "端口不合法"
        try:
            self.approved_addresses(parts.hostname, port)
        except PolicyBlockedError as exc:
            return False, str(exc)
        return True, ""

    def require(self, url: str) -> None:
        allowed, reason = self.allowed(url)
        if not allowed:
            raise PolicyBlockedError(reason)


class HostRateLimiter:
    """按主机限速。**每台主机可以有各自的下限**（robots `Crawl-delay`）。"""

    def __init__(self, delay_seconds: float) -> None:
        self.delay = max(0.0, delay_seconds)
        self._last: dict[str, float] = {}
        #: 每台主机的**额外下限**（秒）。由 robots `Crawl-delay` 设置。
        self._host_delay: dict[str, float] = {}
        self._lock = threading.Lock()

    def set_host_delay(self, url: str, seconds: float | None) -> None:
        """把某台主机的限速下限设为 *seconds*（`None` 表示清除）。

        ★ 只**提高**、不降低：站点声明 `Crawl-delay: 10` 而配置写 `delay_seconds: 1`
        时，必须按 10 秒走 —— 否则「尊重 robots」只尊重了允许路径，没尊重**节奏**，
        而后者恰恰是站点最容易因此封禁我们的那一项。
        反过来（站点声明 0.1、配置写 1）仍按配置的 1 —— 用户的配置是下限。
        """
        host = (urlsplit(url).hostname or "").lower()
        if not host:
            return
        with self._lock:
            if seconds is None or seconds <= 0:
                self._host_delay.pop(host, None)
            else:
                self._host_delay[host] = float(seconds)
            _bound_fifo(self._host_delay, _HOST_RATE_MAX_HOSTS)

    def _delay_for(self, host: str) -> float:
        """该主机的实际等待间隔（配置值与 robots 声明的**较大者**）。"""
        return max(self.delay, self._host_delay.get(host, 0.0))

    def wait(self, url: str) -> None:
        host = (urlsplit(url).hostname or "").lower()
        with self._lock:
            now = time.monotonic()
            scheduled = max(now, self._last.get(host, 0.0) + self._delay_for(host))
            # Reserve this host's slot while holding the lock, then sleep outside it.
            # Otherwise one delayed host serializes requests to every other host.
            self._last[host] = scheduled
            _bound_fifo(self._last, _HOST_RATE_MAX_HOSTS)
        remaining = scheduled - now
        if remaining > 0:
            time.sleep(remaining)


class AsyncHostRateLimiter:
    """异步版 host 限速器。

    **当前未接入生产路径**：抓取统一使用同步的 :class:`HostRateLimiter`（单请求与
    批量路径共享同一实例，见 ``tests/unit/fetching/test_rate_limiter_unified.py``），
    异步上下文里经 ``asyncio.to_thread`` 桥接。本类保留以备将来需要「原生异步、
    无线程跳」的限速实现；在接线前不要假定它已被使用。
    """

    def __init__(self, delay_seconds: float) -> None:
        self.delay = max(0.0, delay_seconds)
        self._last: dict[str, float] = {}
        self._lock = asyncio.Lock()

    async def wait(self, url: str) -> None:
        host = (urlsplit(url).hostname or "").lower()
        async with self._lock:
            now = time.monotonic()
            scheduled = max(now, self._last.get(host, 0.0) + self.delay)
            self._last[host] = scheduled
            _bound_fifo(self._last, _HOST_RATE_MAX_HOSTS)
        remaining = scheduled - now
        if remaining > 0:
            await asyncio.sleep(remaining)


@dataclass(slots=True)
class _RobotsCacheEntry:
    expires_at: float
    policy: urllib.robotparser.RobotFileParser | bool
    #: 上一次成功读取时的 `Last-Modified`（HTTP 日期）。TTL 到期后用它做
    #: `If-Modified-Since` 重验证（★ 2026-12-05 补：此前固定 TTL、无重验证）。
    last_modified: str = ""
    #: 上一次响应的 `ETag`；与 `last_modified` 同为重验证凭据。
    etag: str = ""
    ranking_agent: str = ""


@dataclass(slots=True)
class _RobotsLoad:
    """一次 `_load` 的结果：策略 + 本次生效的 TTL + 重验证凭据。"""

    policy: urllib.robotparser.RobotFileParser | bool
    ttl: float
    last_modified: str = ""
    etag: str = ""
    #: 本次是否是 304 重验证（沿用了上一份策略）。
    revalidated: bool = False
    ranking_agent: str = ""


def _ranking_response(response: Any, requested: str, headers: list[tuple[str, str]]) -> bool:
    """Only an intact, direct, reusable HTTP 200 is positive ranking evidence."""
    try:
        return (response.status == 200 and response.url == requested
                and not any((key.lower() == "cache-control" and ("no-store" in value.lower()
                                                                 or "no-cache" in value.lower()))
                            or (key.lower() == "age" and value.strip() != "0") for key, value in headers))
    except Exception:
        # Optional metadata must not change ordinary robots access or trigger a retry.
        return False


def _verified_robots_text(response: Any, requested: str, headers: list[tuple[str, str]], body: bytes) -> str:
    """Accept one direct, complete policy. This check never grants access."""
    keys = [key.lower() for key, _ in headers]
    if (response.status != 200 or response.geturl() != requested
            or keys.count("content-type") != 1 or keys.count("content-length") != 1
            or _header_value(headers, "content-length") != str(len(body))
            or not re.fullmatch(r'text/plain(?:[ \t]*;[ \t]*charset=(?:utf-8|"utf-8"))?',
                                _header_value(headers, "content-type"), re.I | re.ASCII)
            or {"content-range", "content-encoding", "transfer-encoding", "location", "refresh",
                "www-authenticate", "proxy-authenticate", "retry-after"}.intersection(keys)):
        raise ValueError("robots.txt 没有可核实的完整直接响应")
    text = body.decode("utf-8").replace("\r\n", "\n")
    if re.search(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u2028\u2029<>]", text):
        raise ValueError("robots.txt 含不支持的文本")
    # Check shape, not permissions. Avoid group-selection and wildcard differences
    # across Python versions. Do not discard unknown directives or join groups.
    group = rules = closed = False
    for raw in text.split("\n"):
        line = raw.partition("#")[0].strip(" \t")
        if not line:
            closed = group
        elif not group and re.fullmatch(r"user-agent[ \t]*:[ \t]*\*", line, re.I | re.ASCII):
            group = True
        elif group and not closed and re.fullmatch(
            r"(?:allow|disallow)[ \t]*:[ \t]*/[a-z0-9._~/-]*", line, re.I | re.ASCII,
        ):
            rules = True
        else:
            raise ValueError("robots.txt 不符合受支持的单规则组格式")
    if not rules:
        raise ValueError("robots.txt 缺少路径规则")
    return text


class RobotsPolicy:
    def __init__(
        self,
        config: AppConfig,
        *,
        opener: Any | None = None,
        egress: Any | None = None,
        revalidation_floor: float | None = None,
    ) -> None:
        self.config = config
        http = config.section("http")
        #: ★ 2026-12-05：`max-age=0` 时重验证的最小间隔（秒）。
        #: 缺省取模块常量；**可注入**是为测试能钉住"下限生效"与"配置写 0 仍不缓存"
        #: 两条判据而不必改模块常量。
        self.revalidation_floor = (
            _MIN_REVALIDATION_SECONDS if revalidation_floor is None else max(0.0, float(revalidation_floor))
        )
        self.require_verified = require_verified_robots(config)
        self.enabled = bool(http.get("respect_robots", True))
        self.fail_closed = bool(http.get("robots_fail_closed", True))
        self.user_agent = str(http.get("user_agent", "OmniCrawler"))
        self.timeout = float(http.get("timeout_seconds", 25))
        self.ttl = max(0.0, float(http.get("robots_cache_ttl_seconds", 3600)))
        self.max_bytes = max(1024, int(http.get("robots_max_bytes", 2_000_000)))
        self._cache: dict[str, _RobotsCacheEntry] = {}
        self._origin_locks: dict[str, threading.Lock] = {}
        self._lock = threading.Lock()
        self._opener = opener
        self._egress = egress
        self._opener_lock = threading.Lock()
        #: origin → 该站点声明的 `Crawl-delay`（秒）。只由 `_record_crawl_delay` 写。
        self.crawl_delays: dict[str, float] = {}
        #: `http.crawl_delay_cap_seconds`：上限（秒）。缺省 60；显式 `0` 表示**不设上限**。
        self.crawl_delay_cap = _parse_crawl_delay_cap(http.get("crawl_delay_cap_seconds"))
        #: 被钳制过的 origin → (站点声明值, 生效值)。**供诊断与测试读取**。
        #: 存在的意义：钳制本身是静默行为，而静默的"变慢"用户无法解释。
        self.crawl_delay_clamps: dict[str, tuple[float, float]] = {}
        #: A-P2-7：最近一次 robots 加载失败的分类诊断（类型 / 摘要 / 判定结果），供测试与排障读取。
        self.last_error: dict[str, str | bool] | None = None
        #: origin → 该站点在 robots.txt 里声明的 `Sitemap:` 地址（**只读缓存，不发请求**）。
        #:
        #: ★ 2026-12-05 实测：标准库**已经解析**它（`parser.sitemaps`），全仓零读取 ——
        #:   只在 robots.txt 里声明 sitemap 的站点（大量中小站、WordPress 默认）
        #:   **一条 URL 都发现不了**。这里补读取点；是否拿它当发现入口由
        #:   `sources` 侧决定（见 `GenericSource`），本类不做任何抓取动作。
        self.sitemaps: dict[str, tuple[str, ...]] = {}
        #: origin → 站点声明的 `Request-rate: requests/seconds`（原始声明值）。
        #: 同上：标准库已解析、此前零读取。**只记录与提示**，不单独改变节奏 ——
        #: 节奏下限由 `Crawl-delay` 与用户 `delay_seconds` 决定（见 `_record_crawl_delay`）。
        self.request_rates: dict[str, tuple[int, int]] = {}
        #: origin → 该站点的 AI / 索引声明（`Content-Signal` 等）。**只记录，不拒绝**。
        #: 判据见 `security/robots_signals.py`：草案字段、用户显式授权在先。
        self.signals: dict[str, RobotsSignals] = {}
        #: origin → 上一次 robots.txt 响应给出的缓存有效期来源（诊断用）。
        #: 值是 `("max-age", 秒)` / `("expires", 秒)` / `("config", 秒)`。
        self.ttl_sources: dict[str, tuple[str, float]] = {}

    def cached_explicitly_allows(self, url: str) -> bool:
        """Positive *ranking* evidence only. Never load, revalidate or grant access."""
        if not self.enabled or not self.fail_closed or not self.user_agent:
            return False
        if not re.fullmatch(r"https?://[A-Za-z0-9.\[\]:_-]+/[\w.~/-]*", url, re.ASCII):
            return False
        try:
            parts = urlsplit(url)
            if (not parts.hostname or parts.port == 0 or parts.path == "/robots.txt"
                    or "//" in parts.path or any(p in {".", ".."} for p in parts.path.split("/"))):
                return False
            origin = f"{parts.scheme}://{parts.netloc}"
            with self._lock:
                entry = self._cache.get(origin)
                if entry is None or entry.ranking_agent != self.user_agent or not entry.expires_at > time.monotonic():
                    return False
            # True can mean HTTP 4xx or fail-open. Even a parsed file may
            # implicitly allow an unknown path or an unmatched user agent.
            policy = entry.policy
            if not isinstance(policy, ConservativeRobots) or getattr(policy, "url", None) != f"{origin}/robots.txt":
                return False
            if not policy.explicitly_allows(self.user_agent, url, parts.path):
                return False
            with self._lock:
                return (self.enabled and self.fail_closed and self._cache.get(origin) is entry
                        and entry.ranking_agent == self.user_agent and entry.expires_at > time.monotonic())
        except (ValueError, AttributeError, TypeError):
            return False

    def allowed(self, url: str) -> bool:
        if not self.enabled:
            return True
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        now = time.monotonic()
        with self._lock:
            entry = self._cache.get(origin)
            origin_lock = self._origin_locks.setdefault(origin, threading.Lock())
        if entry is None or entry.expires_at <= now:
            with origin_lock:
                with self._lock:
                    entry = self._cache.get(origin)
                if entry is not None and entry.expires_at > time.monotonic():
                    policy = entry.policy
                else:
                    # ★ 2026-12-05：过期条目**不是丢掉重抓**，而是带着上一份的
                    #   Last-Modified / ETag 去重验证（304 ⇒ 沿用上一份策略）。
                    loaded = self._load(origin, previous=entry)
                    policy = loaded.policy
                    if self.require_verified and isinstance(policy, ConservativeRobots):
                        # Strict checks are single-use. Never retain a policy or its
                        # validators, not even for the normal revalidation floor.
                        # Failures can still throttle further checks by caching False.
                        with self._lock:
                            self._cache.pop(origin, None)
                            _bound_fifo(self._origin_locks, _ROBOTS_CACHE_MAX_ORIGINS)
                        return policy.can_fetch(self.user_agent, url)
                    with self._lock:
                        self._cache[origin] = _RobotsCacheEntry(
                            time.monotonic() + loaded.ttl,
                            policy,
                            last_modified=loaded.last_modified,
                            etag=loaded.etag,
                            ranking_agent=loaded.ranking_agent,
                        )
                        # A-P3-1：缓存与锁表同步封顶；缓存淘汰后回收对应 origin 锁。
                        _bound_fifo(self._cache, _ROBOTS_CACHE_MAX_ORIGINS)
                        for stale in [key for key in self._origin_locks if key not in self._cache]:
                            self._origin_locks.pop(stale, None)
                        _bound_fifo(self._origin_locks, _ROBOTS_CACHE_MAX_ORIGINS)
        else:
            policy = entry.policy
        if isinstance(policy, bool):
            return policy
        return policy.can_fetch(self.user_agent, url)

    def _load(
        self,
        origin: str,
        *,
        previous: _RobotsCacheEntry | None = None,
    ) -> _RobotsLoad:
        """取一次 robots.txt 并解析；返回**策略 + 本次生效的 TTL + 重验证凭据**。

        ★ 2026-12-05 两处变化：

        1. **TTL 由响应头决定上限**：`Cache-Control: max-age` 与 `Expires` 与
           `http.robots_cache_ttl_seconds` 取**较小者**。此前是固定 TTL，
           长跑监控任务会沿用一小时前的 robots。
        2. **到期重验证**：TTL 到期后带 `If-Modified-Since` / `If-None-Match` 请求；
           304 时**沿用上一份策略**（不是"失败"，也不是"放行"）。
        """
        parser = ConservativeRobots(f"{origin}/robots.txt")
        parser.set_url(f"{origin}/robots.txt")
        try:
            opener = self._safe_opener()
            headers = {"User-Agent": self.user_agent, "Accept": "text/plain,*/*;q=0.1"}
            if previous is not None and not self.require_verified:
                # ★ 只在**有过期条目**时带条件头：没有 previous 就发条件请求是无意义地
                #   声明"我有一份你没见过的副本"。
                if previous.last_modified:
                    headers["If-Modified-Since"] = previous.last_modified
                if previous.etag:
                    headers["If-None-Match"] = previous.etag
            request = urllib.request.Request(f"{origin}/robots.txt", headers=headers)
            if self._egress is None:
                # P0 fail-closed（优化方案 §14.2）：调用方注入了 opener 却没有接 EgressBroker，
                # 属于接线缺陷而非网络故障——一律拒绝出网，不受 robots_fail_closed 开关影响。
                self._record_robots_outcome(
                    origin, "policy", "未接入 EgressBroker：拒绝直连抓取 robots.txt（fail-closed）", False,
                )
                return _RobotsLoad(False, self.ttl)
            # The pinned HTTP response wraps recv, so the task's existing
            # read deadline can end a blocked robots read, not just reject the
            # finished response. Injected/legacy openers keep their own IO.
            end = getattr(self._egress, "runtime_deadline", None)
            deadline = (ReadDeadline(float(end), self.timeout)
                        if isinstance(end, (int, float)) and not isinstance(end, bool) and self.timeout > 0 else None)
            scope = use_read_deadline(deadline) if deadline is not None else nullcontext()
            with self._egress.request(
                request.full_url,
                purpose="robots",
                headers={str(key): str(value) for key, value in request.header_items()},
                read_only=True,
            ), scope, classify_deadline():
                check_read_deadline()
                try:
                    with opener.open(request, timeout=self.timeout) as response:
                        check_read_deadline()
                        body = read_bounded(response, self.max_bytes, egress=self._egress, label="robots.txt")
                        check_read_deadline()
                        response_headers = header_items(getattr(response, "headers", None))
                        rankable = _ranking_response(response, request.full_url, response_headers)
                        if self.require_verified:
                            text = _verified_robots_text(response, request.full_url, response_headers, body)
                        else:
                            text = body.decode("utf-8", errors="replace")
                except OSError as exc:
                    # Do not turn late transport errors into policy/cache
                    # decisions. Reuse the same cutoff while the broker owns
                    # the slot, and let its stop/permission checks take priority.
                    cause = exc.reason if isinstance(exc, urllib.error.URLError) else exc
                    if cause is not exc and isinstance(cause, TaskStoppedError):
                        raise cause from None
                    if deadline is not None and (
                        isinstance(exc, urllib.error.HTTPError)
                        or (isinstance(cause, OSError) and not isinstance(exc, PermissionError)
                            and not isinstance(cause, PermissionError))
                    ):
                        try:
                            deadline.remaining()
                        except TimeoutError:
                            if isinstance(exc, urllib.error.HTTPError):
                                exc.close()
                            raise
                    raise
            parser.parse(text.splitlines())
            self._record_crawl_delay(origin, parser, text)
            self._record_sitemaps(origin, parser, text)
            self._record_request_rate(origin, parser, text)
            self._record_signals(origin, text, response_headers)
            self._audit_declarations(origin)
            if self.require_verified:
                self.ttl_sources[origin] = ("single-use", 0.0)
                _bound_fifo(self.ttl_sources, _ROBOTS_CACHE_MAX_ORIGINS)
                return _RobotsLoad(parser, 0.0)
            ttl, source = self._response_ttl(response_headers)
            self.ttl_sources[origin] = source
            _bound_fifo(self.ttl_sources, _ROBOTS_CACHE_MAX_ORIGINS)
            return _RobotsLoad(
                parser,
                ttl,
                last_modified=_header_value(response_headers, "last-modified"),
                etag=_header_value(response_headers, "etag"),
                # A revalidation throttle is not an extension of consent.
                ranking_agent=headers["User-Agent"] if rankable and source[0] != "floor" else "",
            )
        except urllib.error.HTTPError as exc:
            if self.require_verified:
                self._record_robots_outcome(origin, "http", f"HTTP {exc.code}", False)
                return _RobotsLoad(False, self.ttl)
            if exc.code == 304 and previous is not None:
                # ★ 304 = "你那份还是新的"。沿用上一份策略与凭据，只刷新 TTL。
                #   不能落到下面的 4xx/5xx 分支：304 不在 400..499 里，会被算成
                #   fail_closed 拒绝 —— 那是把"没变"读成"坏了"。
                ttl, source = self._response_ttl(header_items(getattr(exc, "headers", None)))
                self.ttl_sources[origin] = source
                _bound_fifo(self.ttl_sources, _ROBOTS_CACHE_MAX_ORIGINS)
                LOGGER.info("robots.txt 未变更（HTTP 304），沿用已缓存的策略 [%s]", origin)
                return _RobotsLoad(
                    previous.policy, ttl,
                    last_modified=previous.last_modified, etag=previous.etag, revalidated=True,
                )
            # 4xx 视为站点未配置 robots（允许）；5xx 按 fail_closed 语义收敛。
            allowed = True if 400 <= exc.code < 500 else not self.fail_closed
            self._record_robots_outcome(origin, "http", f"HTTP {exc.code}", allowed)
            return _RobotsLoad(allowed, self.ttl)
        except (TaskQuotaExhaustedError, TaskStoppedError):
            raise  # The broker decided quota/stop, not site policy. Do not cache either.
        except Exception as exc:
            # A-P2-7：DNS / 超时 / 解析 / 其它分别分类落诊断日志与审计事件；
            # fail_closed 语义保持不变（拒绝或放行只由 self.fail_closed 决定）。
            kind, detail = classify_robots_error(exc)
            allowed = not self.fail_closed
            self._record_robots_outcome(origin, kind, detail, allowed)
            return _RobotsLoad(allowed, self.ttl)

    def _response_ttl(self, headers: list[tuple[str, str]]) -> tuple[float, tuple[str, float]]:
        """本次生效的 TTL（秒）与它的来源。

        判据（★ 2026-12-05）：

        * `Cache-Control: max-age=N` 与 `Expires` 都是**上限**，与
          `http.robots_cache_ttl_seconds` 取较小者 —— 站点说 60 秒就不许我们缓存一小时；
        * 认不出的头 / 非数字 / 负数一律**不参与**（不猜一个有效期出来）；
        * ★ 下限 `_MIN_REVALIDATION_SECONDS`：站点写 `max-age=0` 时若真的每次
          `allowed()` 都发一次 robots 请求，一个 1000 页的任务会变成 1000 次
          robots 请求 —— 那是我们自己把对方打疼。下限取 `min(配置 TTL, 5 秒)`，
          语义是"最多 5 秒的过期窗口"，且**永不超过配置 TTL**（配置写 0 仍然是"不缓存"）。
        """
        bounds: list[tuple[str, float]] = []
        for name, value in headers:
            header = name.strip().lower()
            if header == "cache-control":
                for directive in str(value).split(","):
                    key, _, raw = directive.partition("=")
                    if key.strip().lower() != "max-age":
                        continue
                    try:
                        seconds = float(raw.strip().strip('"'))
                    except ValueError:
                        continue
                    if math.isfinite(seconds) and seconds >= 0:
                        bounds.append(("max-age", seconds))
            elif header == "expires":
                parsed = email.utils.parsedate_tz(str(value))
                if parsed is None:
                    continue
                try:
                    epoch = email.utils.mktime_tz(parsed)
                except (TypeError, ValueError, OverflowError):
                    continue
                bounds.append(("expires", max(0.0, epoch - time.time())))
        ttl, source = self.ttl, ("config", self.ttl)
        for name, seconds in bounds:
            if seconds < ttl:
                ttl, source = seconds, (name, seconds)
        floor = min(self.ttl, self.revalidation_floor)
        if ttl < floor:
            ttl, source = floor, ("floor", floor)
        return ttl, source

    #: 该 origin 声明的 `Crawl-delay`（秒）；没声明或解析不出就**不登记**。
    def _record_crawl_delay(
        self,
        origin: str,
        parser: urllib.robotparser.RobotFileParser,
        text: str = "",
    ) -> None:
        """读 robots 的 `Crawl-delay` 并登记到 `self.crawl_delays`（按 origin 键）。

        ## 为什么要读它

        本仓一直只读 `Allow`/`Disallow`（`can_fetch`），**从没读过 `Crawl-delay`**。
        而站点用它表达的是「别抓太快」—— 那是比"能不能抓"更容易导致**封禁**的一项。
        实测 `urllib.robotparser` 本来就解析了它（`parser.crawl_delay(agent)`），
        只是没人读。

        ## 判据

        * 只读**本仓 UA 对应的那一条**（`crawl_delay(user_agent)`），不做跨 UA 推断；
        * ★ 2026-12-05：**不依赖** `parser.crawl_delay` 单一来源 —— 标准库对
          `Crawl-delay: 0.5` 会静默返回 `None`（`isdigit()` 只认整数）。
          本方法按行扫描（`_scan_crawl_delay`）并与标准库**交叉校验**；
        * 解析不出 / 没声明 ⇒ 不登记（**不猜一个默认值**）；
        * 上限由 `http.crawl_delay_cap_seconds` 控制（默认 60 秒；`0` 表示不设上限）：
          真实站点的 `Crawl-delay` 偶有写成 3600 的，照抄会让一次采集停摆一小时 ——
          那是"严格到不可用"，与安全无关；
        * ★ **被钳制时打 WARNING 并记进 `crawl_delay_clamps`**：静默的"变慢"
          用户无法解释，维护者也无从判断该调上限还是接受站点就是慢。
        """
        try:
            library_value = parser.crawl_delay(self.user_agent)
        except Exception:  # noqa: BLE001 - robots 文件来自不可信站点，解析异常不该中断
            library_value = None
        # ★ 2026-12-05：标准库把**小数**声明静默丢掉（`isdigit()` 对 `0.5` 为 False），
        #   所以 `parser.crawl_delay()` 返回 `None` **不等于站点没声明**。
        #   自己按行扫，两边交叉校验：
        #   * 标准库有值、我们也扫到 ⇒ 必须一致，不一致打 WARNING（同一份文件两个答案）；
        #   * 标准库没值、我们扫到小数 ⇒ 记 INFO「标准库丢弃了分数声明，已按 X 秒执行」；
        #   * 两者都没有 ⇒ 才算"没声明"。
        scanned = _scan_crawl_delay(text, self.user_agent)
        library_seconds: float | None = None
        if library_value is not None:
            try:
                library_seconds = float(library_value)
            except (TypeError, ValueError):
                library_seconds = None
        seconds = scanned if scanned is not None else library_seconds
        if seconds is None:
            self.crawl_delays.pop(origin, None)
            self.crawl_delay_clamps.pop(origin, None)
            return
        if scanned is not None and library_seconds is not None and abs(scanned - library_seconds) > 1e-9:
            # 同一份 robots.txt 两个答案 ⇒ 说明我们的行扫描或标准库的 UA 匹配有分歧，
            # 必须让维护者看见，而不是悄悄取其中一个。
            LOGGER.warning(
                "robots.txt 的 Crawl-delay 两个读数不一致（按行扫描=%g 秒，标准库=%g 秒）；"
                "按 %g 秒执行 [%s]",
                scanned, library_seconds, scanned, origin,
            )
        elif scanned is not None and library_seconds is None:
            LOGGER.info(
                "robots.txt 声明的分数 Crawl-delay=%g 秒被标准库丢弃（urllib.robotparser 只认整数），"
                "已按 %g 秒执行 [%s]",
                scanned, scanned, origin,
            )
        declared = max(0.0, seconds)
        cap = self.crawl_delay_cap
        effective = declared if cap is None else min(declared, cap)
        self.crawl_delays[origin] = effective
        if effective < declared:
            # ★ 2026-12-04：钳制**必须可见**。
            #   静默的"变慢"用户无法解释：「我配了 delay_seconds=1，为什么每页等一分钟？」
            #   而维护者也需要知道「这个站点声明了 3600，我按上限执行」这件事，
            #   否则他无从判断该调 cap 还是该承认站点就是慢。
            self.crawl_delay_clamps[origin] = (declared, effective)
            LOGGER.warning(
                "robots.txt 声明 Crawl-delay=%g 秒，超过上限 %g 秒；按 %g 秒执行 [%s]。"
                "（上限由 http.crawl_delay_cap_seconds 控制，设为 0 表示不设上限）",
                declared, cap, effective, origin,
            )
        else:
            # ★ 反向判据：**未超上限时不得警告、也不得留钳制记录**。
            self.crawl_delay_clamps.pop(origin, None)
        # 与本类其它表同一纪律：无界字典会成为慢泄漏源（长时间跑多站点的监控任务）。
        _bound_fifo(self.crawl_delays, _ROBOTS_CACHE_MAX_ORIGINS)
        _bound_fifo(self.crawl_delay_clamps, _ROBOTS_CACHE_MAX_ORIGINS)

    def _record_sitemaps(
        self,
        origin: str,
        parser: urllib.robotparser.RobotFileParser,
        text: str = "",
    ) -> None:
        """登记该站点在 robots.txt 里声明的 `Sitemap:` 地址。

        ★ 2026-12-05 实测：标准库**已经解析**它们（`parser.sitemaps`），而全仓
        `site_maps` 零命中 —— 只在 robots 里声明 sitemap 的站点（大量中小站、
        WordPress 默认）**一条 URL 都发现不了**。

        判据：
        * 标准库的 `parser.site_maps()` 与自己的行扫描**合并去重**（两者都认，
          标准库对 `Sitemap:` 行的处理与 `User-agent` 无关，行扫描兜住它漏掉的形态）；
        * **只记录**：本方法不发起任何请求、不改抓取范围。
          是否把它当发现入口由 `sources` 侧决定。
        """
        declared: list[str] = []
        try:
            for item in parser.site_maps() or ():
                value = str(item).strip()
                if value and value not in declared:
                    declared.append(value)
        except Exception:  # noqa: BLE001 - robots 来自不可信站点，取不到就只靠行扫描
            LOGGER.debug("标准库 site_maps() 读取失败，退回按行扫描", exc_info=True)
        for value in _scan_sitemaps(text):
            if value not in declared:
                declared.append(value)
        if declared:
            self.sitemaps[origin] = tuple(declared)
        else:
            self.sitemaps.pop(origin, None)
        _bound_fifo(self.sitemaps, _ROBOTS_CACHE_MAX_ORIGINS)

    def _record_request_rate(
        self,
        origin: str,
        parser: urllib.robotparser.RobotFileParser,
        text: str = "",
    ) -> None:
        """登记 `Request-rate: requests/seconds`（标准库已解析、此前零读取）。

        ★ **只记录与提示**：节奏下限仍由 `Crawl-delay` 与用户 `delay_seconds` 决定。
        `Request-rate` 与 `Crawl-delay` 语义重叠（都是"别太快"），两条同时生效时
        取哪一条是策略决定 —— 擅自按其中一条改节奏会让"为什么变慢"无法解释。

        ★ 与 `Crawl-delay` 同一纪律：标准库读数与行扫描**交叉校验**，
        不一致时以行扫描为准并打 WARNING（同一份文件不该有两个答案）。
        """
        library_rate: tuple[int, int] | None = None
        try:
            declared = parser.request_rate(self.user_agent)
        except Exception:  # noqa: BLE001 - robots 来自不可信站点，解析异常不该中断
            declared = None
        if declared is not None:
            try:
                library_rate = (int(declared.requests), int(declared.seconds))
            except (AttributeError, TypeError, ValueError):
                library_rate = None
        scanned = _scan_request_rate(text, self.user_agent)
        rate = scanned if scanned is not None else library_rate
        if rate is None or rate[0] <= 0 or rate[1] <= 0:
            self.request_rates.pop(origin, None)
            return
        if scanned is not None and library_rate is not None and scanned != library_rate:
            LOGGER.warning(
                "robots.txt 的 Request-rate 两个读数不一致（按行扫描=%d/%d，标准库=%d/%d）；"
                "记录按行扫描的结果 [%s]",
                scanned[0], scanned[1], library_rate[0], library_rate[1], origin,
            )
        self.request_rates[origin] = rate
        _bound_fifo(self.request_rates, _ROBOTS_CACHE_MAX_ORIGINS)

    def _record_signals(
        self,
        origin: str,
        text: str,
        response_headers: list[tuple[str, str]] | None = None,
    ) -> None:
        """登记该站点的 AI / 索引声明（**只记录与提示，不自动拒绝**）。

        判据见 `security/robots_signals.py`：`Content-Signal` 不是 IETF 标准、
        `aipref` 仍是草案，且用户是显式授权方 —— 按草案字段自动拒绝会与授权冲突。
        但**必须留痕**：不记录等于隐瞒，交付物里的合规叙述就无法覆盖真实行为。
        """
        found = signals_from_robots_text(text)
        if response_headers:
            # ★ 传**摊平的列表**而不是 dict：同名头可以出现多次
            #   （`X-Robots-Tag` 就是典型），转 dict 会让后者覆盖前者。
            found = found.merge(signals_from_headers(response_headers))
        if found.is_empty:
            self.signals.pop(origin, None)
            return
        self.signals[origin] = found
        _bound_fifo(self.signals, _ROBOTS_CACHE_MAX_ORIGINS)
        if found.ai_training_declined():
            # ★ 这是**提示**，不是拒绝：抓取行为不变，但用户与审计都能看见
            #   「站点声明过不要用于 AI 训练，而本次采集照常进行」。
            LOGGER.info(
                "站点声明拒绝 AI 训练用途（%s）；已记录，本次采集**不因此拒绝** [%s]。"
                "如需遵守，请在任务侧停止采集该站点。",
                found.to_dict(), origin,
            )

    def _audit_declarations(self, origin: str) -> None:
        """把本次读到的声明写进审计事件（append-only）。

        ★ 判据：声明必须**落审计**，否则「我们看到了」无从核对。
        写失败**不阻断** robots 判定（与 `_record_robots_outcome` 同一取舍）。
        """
        if self._egress is None:
            return
        payload: dict[str, Any] = {
            "origin": origin,
            "sitemaps": list(self.sitemaps.get(origin, ())),
            "request_rate": list(self.request_rates[origin]) if origin in self.request_rates else None,
            "crawl_delay": self.crawl_delays.get(origin),
            "signals": self.signals[origin].to_dict() if origin in self.signals else None,
        }
        # 写入通道两条，取其一（**都不能静默丢弃**，否则"记录了"是假的）：
        #   1. `EgressBroker.record_robots_declarations(origin, payload)` —— 公开方法，
        #      归属 `security/egress.py`（**不在本次写作用域内**，待接线）；
        #   2. 退到 `EgressBroker._audit("robots_declarations", ...)` —— 现有 append-only
        #      审计漏斗（`test_egress_audit_rotation` 已在用它），事件名与现有
        #      `robots_issue`（加载失败）区分开，不会污染失败诊断。
        try:
            recorder = getattr(self._egress, "record_robots_declarations", None)
            if callable(recorder):
                recorder(origin, payload)
                return
            audit = getattr(self._egress, "_audit", None)
            if callable(audit):
                audit("robots_declarations", url=f"{origin}/robots.txt", **payload)
        except Exception:  # noqa: BLE001 - 审计写入失败不得反向阻断 robots 判定
            LOGGER.debug("robots 声明审计事件写入失败", exc_info=True)

    def crawl_delay_clamp_for(self, url: str) -> tuple[float, float] | None:
        """该地址所属 origin 是否**被钳制**过；返回 `(站点声明, 生效值)`，未钳制返回 `None`。

        ★ 只读缓存，不触发网络请求（与 crawl_delay_for 同一纪律）。
        存在的意义：钳制会改变实际抓取节奏，用户必须能查到「为什么变慢了」。
        """
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        return self.crawl_delay_clamps.get(origin)

    def crawl_delay_for(self, url: str) -> float | None:
        """该地址所属 origin 声明的 `Crawl-delay`（没声明返回 `None`）。

        ★ 只读**已缓存**的 robots 结果：本方法**不触发**网络请求。
        调用方应在 `allowed(url)` 之后读它（那次调用已保证 robots 已加载）。
        """
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        return self.crawl_delays.get(origin)

    def sitemaps_for(self, url: str) -> tuple[str, ...]:
        """该地址所属 origin 在 robots.txt 里声明的 `Sitemap:` 地址。

        ★ 与 `crawl_delay_for` 同一纪律：**只读缓存、不额外发请求**。
        没声明或 robots 尚未加载 ⇒ 返回**空元组**（不是 `None` ——
        「没有声明」与「有声明但为空」在调用侧是同一件事，而空元组不会
        逼调用方写 `or []`）。
        """
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        return tuple(self.sitemaps.get(origin, ()))

    def request_rate_for(self, url: str) -> tuple[int, int] | None:
        """该 origin 声明的 `Request-rate: requests/seconds`（未声明返回 `None`）。

        ★ 只读缓存、不额外发请求。**只用于提示与诊断**，不改变抓取节奏。
        """
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        return self.request_rates.get(origin)

    def signals_for(self, url: str) -> RobotsSignals:
        """该 origin 的 AI / 索引声明（未读到返回空声明对象）。

        ★ 只读缓存、不额外发请求；返回的是**记录对象**，没有任何放行语义。
        """
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        return self.signals.get(origin, RobotsSignals())

    #: 4xx 的 robots.txt 是**正常情况**（站点没有配 robots），不是"加载失败"。
    #: ★ 2026-11-27 实测：books.toscrape / quotes.toscrape 都返回 404，
    #:   于是每次运行第一屏都有一行 WARNING「robots.txt 加载失败 … 判定=允许」——
    #:   一句话里同时说了"失败"和"允许"，用户只能怀疑是不是哪里坏了。
    _NO_ROBOTS_STATUS = frozenset({404, 410})

    def _record_robots_outcome(self, origin: str, kind: str, detail: str, allowed: bool) -> None:
        self.last_error = {"kind": kind, "detail": detail, "allowed": allowed, "origin": origin}
        if self._is_simply_absent(kind, detail, allowed):
            # 站点根本没写 robots.txt：这是**正常状态**，不是故障，也不该占 WARNING。
            # 但仍要留痕（排查"为什么抓了不该抓的"时需要它），所以降到 INFO。
            LOGGER.info(
                "站点未配置 robots.txt [%s] %s: %s（按允许处理）",
                kind, origin, detail,
            )
        else:
            LOGGER.warning(
                "robots.txt 加载失败 [%s] %s: %s（fail_closed=%s，判定=%s）",
                kind, origin, detail, self.fail_closed, "允许" if allowed else "拒绝",
            )
        if self._egress is not None:
            try:
                self._egress.record_robots_issue(
                    kind, f"{origin}/robots.txt", detail=detail, allowed=allowed,
                )
            except Exception:  # 审计事件写入失败不得反向阻断 robots 判定
                LOGGER.debug("robots 审计事件写入失败", exc_info=True)

    @classmethod
    def _is_simply_absent(cls, kind: str, detail: str, allowed: bool) -> bool:
        """这次 robots 结果是"站点没有 robots.txt"（正常）还是真故障？

        ★ 判据要**窄**：只有 `kind == "http"` 且状态码在 `_NO_ROBOTS_STATUS` 且判定为允许，
          才算"没有配"。5xx / DNS / 超时 / 解析失败都是真问题，必须继续占 WARNING ——
          把它们一起降级等于把诊断信号关掉。
        """
        if kind != "http" or not allowed:
            return False
        status = str(detail).strip()
        for candidate in cls._NO_ROBOTS_STATUS:
            if f"HTTP {candidate}" == status:
                return True
        return False

    def _safe_opener(self) -> Any:
        if self._opener is not None:
            return self._opener
        with self._opener_lock:
            if self._opener is None:
                # Local import avoids a module cycle: http_client depends on this
                # module for NetworkTargetPolicy.
                from ..fetching.http_client import build_safe_opener
                from .egress import EgressBroker

                if self._egress is None:
                    self._egress = EgressBroker(self.config)
                limit = self.config.section("http").get("max_redirects")
                self._opener = build_safe_opener(
                    self.config,
                    target_policy=self._egress.policy,
                    include_cookies=False,
                    egress=self._egress,
                    allow_redirects=not (type(limit) is int and limit == 0),
                )
        return self._opener


def _site_key(host: str) -> str:
    """站点标识：归一化 ``www.`` 前缀，使 apex 与 ``www.`` 视为同一站点。"""
    return host[4:] if host.startswith("www.") else host


#: 内置「写操作语义」URL 拦截表（走查 R1.4，2026-09-18）。
#:
#: 为什么必须有：GET 形态的写操作一旦被爬虫跟进，就是对第三方的**真实副作用**。
#: 实测（0.13.0）：某电商测试站的商品卡片带「加入购物车」链接，自动配置把它当普通链接跟进 ⇒
#: 60 个响应里 25 个是 ``?add-to-cart=NNN``，交付的 448 条里 **400 条**来自这些页面、
#: 同一商品最多重复 16 次 —— 既动了对方的购物车，又把结果集污染成重复数据。
#:
#: 取向：**宁可少抓，不可产生副作用**。确实需要时用 ``crawl.allow_write_patterns``（正则）放行；
#: 显式的 ``crawl.deny_patterns`` 仍然更优先、且始终生效。
#: 注：``?s=`` 这类**纯检索**参数不在表内 —— 它是读操作，拦掉会破坏"搜索后翻页"这类真实需求。
_BUILTIN_WRITE_GUARD_PATTERNS: tuple[str, ...] = (
    r"[?&]add[-_]?to[-_]?cart=",
    r"[?&]add[-_]?to[-_]?(wishlist|compare)=",
    r"(^|[/?&])cart(/|$|[?&])",
    r"(^|[/?&])checkout(/|$|[?&])",
    r"(^|[/?&])orders?(/|$|[?&])",
    r"(^|[/?&])(logout|signout|sign-out)(/|$|[?&])",
    r"(^|[/?&])(delete|destroy|unsubscribe)(/|$|[?&])",
    r"[?&](delete|remove|destroy|unsubscribe)=",
    r"[?&](action|do)=(delete|remove|update|edit|create|publish)",
    r"(^|[/?&])wp-admin(/|$|[?&])",
    r"(^|[/?&])wp-login\.php",
)
_BUILTIN_WRITE_GUARDS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(pattern, re.IGNORECASE) for pattern in _BUILTIN_WRITE_GUARD_PATTERNS
)
#: 内置保护的拒绝原因（会被写进错误/审计，便于用户判断"为什么这个 URL 没被抓"）
WRITE_GUARD_REASON = "内置写操作保护：URL 含状态变更语义（加入购物车/下单/登出/删除等）"


@dataclass(slots=True)
class ScopePolicy:
    config: AppConfig
    _network: NetworkTargetPolicy = field(init=False, repr=False)
    # A-P3-2：用户正则在策略对象初始化时一次性预编译缓存，判定路径不再逐请求编译。
    _deny_patterns: tuple[re.Pattern[str], ...] = field(init=False, repr=False)
    _allow_patterns: tuple[re.Pattern[str], ...] = field(init=False, repr=False)
    _write_guard_patterns: tuple[re.Pattern[str], ...] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self._network = NetworkTargetPolicy(self.config)
        crawl = self.config.section("crawl")
        self._deny_patterns = tuple(re.compile(str(item)) for item in crawl.get("deny_patterns", []) or [])
        self._allow_patterns = tuple(re.compile(str(item)) for item in crawl.get("allow_patterns", []) or [])
        self._write_guard_patterns = tuple(
            re.compile(str(item), re.IGNORECASE)
            for item in (crawl.get("allow_write_patterns", []) or [])
        )

    def allowed(self, url: str, root_url: str | None = None) -> tuple[bool, str]:
        parts = urlsplit(url)
        network_allowed, reason = self._network.allowed(url)
        if not network_allowed:
            return False, reason
        crawl = self.config.section("crawl")
        host = (parts.hostname or "").lower()
        allow_domains = [str(item).lower() for item in crawl.get("allow_domains", [])]
        # ★ 2026-12-02 修：这里与 `security.egress._domain_matches` 是**同一件事的两份实现**，
        #   而旧写法没有后者的「白名单域必须是多标签」约束：
        #
        #       allow_domains: ["com"]
        #       host = "evil.com"  ⇒ host.endswith(".com") ⇒ **放行整个 TLD**
        #
        #   而 `_domain_matches` 明确写了 FINAL-S8：单标签只允许**精确相等**（如 localhost）。
        #   两处判据不一致时，较宽的那个就是漏洞——这里恰好是宽的一侧。
        if allow_domains and not any(
            host == item or ("." in item and host.endswith("." + item))
            for item in allow_domains
        ):
            return False, "域名不在allow_domains中"
        if root_url and crawl.get("same_host", True):
            root_host = (urlsplit(root_url).hostname or "").lower()
            # apex ⇄ www 的 301 是最常见的重定向形式（scrapethissite.com →
            # www.scrapethissite.com）。严格比较主机名会把这种重定向判成
            # "超出种子站点"，整轮 run 因"无页面交付"失败——归一化 www. 前缀。
            if _site_key(host) != _site_key(root_host):
                return False, "超出种子站点"
        for pattern in self._deny_patterns:
            if pattern.search(url):
                return False, "命中deny_patterns"
        if self._allow_patterns and not any(pattern.search(url) for pattern in self._allow_patterns):
            return False, "未命中allow_patterns"
        # 内置写操作保护（走查 R1.4）：默认拒绝，显式放行表可覆盖。
        if not self._write_guard_exempt(url):
            for guard in _BUILTIN_WRITE_GUARDS:
                if guard.search(url):
                    return False, WRITE_GUARD_REASON
        return True, ""

    def _write_guard_exempt(self, url: str) -> bool:
        """``crawl.allow_write_patterns`` 里任一正则命中即视为显式放行（预编译缓存）。"""
        return any(pattern.search(url) for pattern in self._write_guard_patterns)
