"""robots 缓存的 TTL 必须受响应头约束，到期必须**重验证**而不是闷头沿用。

## 实测的缺陷

固定 TTL、无 `If-Modified-Since` / `max-age` ⇒ 长跑监控任务沿用一小时前的 robots。
站点中途改了 `Disallow`，我们要到 TTL 结束才知道 —— 而那可能正是它改 robots 的原因。

## 判据

1. `Cache-Control: max-age=N` 与 `Expires` 与 `http.robots_cache_ttl_seconds`
   取**较小者**（站点说 60 秒就不许我们缓存一小时）；
2. TTL 到期后带 `If-Modified-Since` / `If-None-Match` 重验证；
   **304 ⇒ 沿用上一份策略**（不是"失败"，更不是 fail-closed 拒绝）；
3. `max-age=0` 有下限 `min(配置 TTL, revalidation_floor)` ——
   `allowed()` 每页都调，`max-age=0` 若真做到每次重抓，一个 1000 页的任务会变成
   1000 次 robots 请求，那是我们自己把对方打疼；
4. 认不出的头 / 非数字 / 负数**不参与**（不猜一个有效期）。
"""

from __future__ import annotations

import contextlib
import email.message
import email.utils
import time
import urllib.error
from pathlib import Path
from typing import Any

import pytest

from omnicrawler.core.config import DEFAULTS, AppConfig
from omnicrawler.security.policy import RobotsPolicy

ORIGIN = "https://site.test"


class _Response:
    def __init__(self, body: bytes, headers: dict[str, str]) -> None:
        self.url = f"{ORIGIN}/robots.txt"
        self.status = 200
        self._body = body
        self.headers = headers

    def read(self, _limit: int = -1) -> bytes:
        return self._body

    def geturl(self) -> str:
        return self.url

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None


class _Opener:
    """可编排的 opener：记录每次请求头，按脚本返回响应或抛异常。"""

    def __init__(self, responses: list[Any]) -> None:
        self._responses = list(responses)
        self.requests: list[dict[str, str]] = []

    def open(self, request: Any, timeout: float | None = None) -> Any:
        self.requests.append({key.lower(): value for key, value in request.header_items()})
        item = self._responses.pop(0) if self._responses else self._responses_last()
        if isinstance(item, Exception):
            raise item
        return item

    def _responses_last(self) -> Any:  # pragma: no cover - 脚本写满时不该走到
        raise AssertionError("opener 脚本已用尽")


class _Egress:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def request(self, _url: str, **_kwargs: object):
        return contextlib.nullcontext()

    def record_response(self, _size: int, **_kwargs: object) -> None:
        return None

    def record_robots_issue(self, *_args: object, **_kwargs: object) -> None:
        return None

    def _audit(self, event: str, *, url: str = "", **details: Any) -> None:
        self.events.append({"event": event, "url": url, **details})


def _policy(
    tmp_path: Path,
    opener: _Opener,
    egress: _Egress,
    **http: object,
) -> RobotsPolicy:
    raw = {
        "project": {"name": "ttl", "workspace": "work"},
        "source": {"kind": "static_html", "seeds": [f"{ORIGIN}/"]},
        "http": {**DEFAULTS["http"], "respect_robots": True, **http},
        "egress": {"enabled": True},
        "session": {"persist_cookies": False, "bridge_to_http": False},
    }
    return RobotsPolicy(
        AppConfig(tmp_path / "task.yaml", tmp_path, raw, tmp_path / "work"),
        opener=opener,
        egress=egress,
    )


def _http_error(code: int, headers: dict[str, str] | None = None) -> urllib.error.HTTPError:
    values = email.message.Message()
    for key, value in (headers or {}).items():
        values[key] = value
    return urllib.error.HTTPError(f"{ORIGIN}/robots.txt", code, "msg", values, None)


# ── TTL 上限 ────────────────────────────────────────────────────────────


def test_max_age_caps_the_configured_ttl(tmp_path: Path) -> None:
    opener = _Opener([_Response(b"User-agent: *\n", {"Cache-Control": "max-age=60"})])
    policy = _policy(tmp_path, opener, _Egress(), robots_cache_ttl_seconds=3600)
    policy.allowed(f"{ORIGIN}/x")
    assert policy.ttl_sources[ORIGIN] == ("max-age", 60.0)


def test_configured_ttl_wins_when_smaller(tmp_path: Path) -> None:
    opener = _Opener([_Response(b"User-agent: *\n", {"Cache-Control": "max-age=7200"})])
    policy = _policy(tmp_path, opener, _Egress(), robots_cache_ttl_seconds=120)
    policy.allowed(f"{ORIGIN}/x")
    assert policy.ttl_sources[ORIGIN] == ("config", 120.0)


def test_expires_caps_the_configured_ttl(tmp_path: Path) -> None:
    future = email.utils.formatdate(time.time() + 30, usegmt=True)
    opener = _Opener([_Response(b"User-agent: *\n", {"Expires": future})])
    policy = _policy(tmp_path, opener, _Egress(), robots_cache_ttl_seconds=3600)
    policy.allowed(f"{ORIGIN}/x")
    name, seconds = policy.ttl_sources[ORIGIN]
    assert name == "expires"
    assert 0 <= seconds <= 31


@pytest.mark.parametrize(
    "cache_control",
    ["max-age=abc", "max-age=-5", "no-store", "public, max-age=nan", ""],
)
def test_unparsable_headers_do_not_shorten_the_ttl(tmp_path: Path, cache_control: str) -> None:
    """★ 认不出的头**不参与**（不猜一个有效期出来）。"""
    opener = _Opener([_Response(b"User-agent: *\n", {"Cache-Control": cache_control})])
    policy = _policy(tmp_path, opener, _Egress(), robots_cache_ttl_seconds=3600)
    policy.allowed(f"{ORIGIN}/x")
    assert policy.ttl_sources[ORIGIN][0] in {"config", "floor"}


def test_max_age_zero_is_floored(tmp_path: Path) -> None:
    """★ `max-age=0` 有下限：`allowed()` 每页都调，不能每次都重抓 robots。"""
    opener = _Opener([_Response(b"User-agent: *\n", {"Cache-Control": "max-age=0"})])
    policy = _policy(tmp_path, opener, _Egress(), robots_cache_ttl_seconds=3600)
    policy.revalidation_floor = 5.0
    policy.allowed(f"{ORIGIN}/x")
    assert policy.ttl_sources[ORIGIN] == ("floor", 5.0)


def test_floor_never_exceeds_the_configured_ttl(tmp_path: Path) -> None:
    """★ 配置写 0 仍然是"不缓存"：下限永不超过用户配置的 TTL。

    判据看**生效秒数**而不是来源名 —— 配置 TTL 为 0 时下限被压成 0，
    无论来源标成 `config` 还是 `floor`，结果都必须是"每页都重验证"。
    """
    opener = _Opener([
        _Response(b"User-agent: *\n", {"Cache-Control": "max-age=0"}),
        _Response(b"User-agent: *\n", {"Cache-Control": "max-age=0"}),
    ])
    policy = _policy(tmp_path, opener, _Egress(), robots_cache_ttl_seconds=0)
    policy.revalidation_floor = 5.0
    policy.allowed(f"{ORIGIN}/x")
    assert policy.ttl_sources[ORIGIN][1] == 0.0
    policy.allowed(f"{ORIGIN}/x")
    assert len(opener.requests) == 2, "配置 TTL=0 ⇒ 不缓存，下一次必须重验证"


# ── 重验证 ──────────────────────────────────────────────────────────────


def test_expired_entry_sends_conditional_headers(tmp_path: Path) -> None:
    """★ TTL 到期后必须带 `If-Modified-Since` / `If-None-Match`，而不是闷头重抓。"""
    first = _Response(
        b"User-agent: *\nDisallow: /private/\n",
        {"Cache-Control": "max-age=0", "Last-Modified": "Wed, 01 Jan 2025 00:00:00 GMT", "ETag": '"v1"'},
    )
    opener = _Opener([first, _Response(b"User-agent: *\n", {"Cache-Control": "max-age=0"})])
    policy = _policy(tmp_path, opener, _Egress(), robots_cache_ttl_seconds=0)
    policy.revalidation_floor = 0.0

    policy.allowed(f"{ORIGIN}/x")
    assert "if-modified-since" not in opener.requests[0], "首次请求不该带条件头"
    time.sleep(0.01)
    policy.allowed(f"{ORIGIN}/x")
    assert opener.requests[1]["if-modified-since"] == "Wed, 01 Jan 2025 00:00:00 GMT"
    assert opener.requests[1]["if-none-match"] == '"v1"'


def test_304_keeps_the_previous_policy(tmp_path: Path) -> None:
    """★★ 304 = "你那份还是新的"：必须沿用上一份策略，**不能**当成 5xx 拒绝。"""
    first = _Response(
        b"User-agent: *\nDisallow: /private/\n",
        {"Cache-Control": "max-age=0", "Last-Modified": "Wed, 01 Jan 2025 00:00:00 GMT"},
    )
    opener = _Opener([first, _http_error(304, {"Cache-Control": "max-age=60"})])
    egress = _Egress()
    policy = _policy(tmp_path, opener, egress, robots_cache_ttl_seconds=0)
    policy.revalidation_floor = 0.0

    assert policy.allowed(f"{ORIGIN}/private/x") is False
    time.sleep(0.01)
    # 站点没变：仍然不允许 /private/（沿用上一份），且不产生失败诊断。
    assert policy.allowed(f"{ORIGIN}/private/x") is False
    assert policy.last_error is None
    assert [event for event in egress.events if event["event"] == "robots_issue"] == []


def test_304_refreshes_the_ttl(tmp_path: Path) -> None:
    """★ 304 之后 TTL 按新响应头刷新（否则会每页重验证一次）。"""
    first = _Response(b"User-agent: *\n", {"Cache-Control": "max-age=0"})
    opener = _Opener([first, _http_error(304, {"Cache-Control": "max-age=600"})])
    # 配置 TTL 给足（3600），让 304 响应里的 max-age=600 能成为**较小者**；
    # 若配置 TTL 是 0，站点说 600 也不能把"不缓存"抬起来（见上一条用例）。
    policy = _policy(tmp_path, opener, _Egress(), robots_cache_ttl_seconds=3600)
    policy.revalidation_floor = 0.0
    policy.allowed(f"{ORIGIN}/x")
    assert policy.ttl_sources[ORIGIN] == ("max-age", 0.0), "首响应 max-age=0 ⇒ 立即到期"
    time.sleep(0.01)
    policy.allowed(f"{ORIGIN}/x")
    assert policy.ttl_sources[ORIGIN] == ("max-age", 600.0)
    assert len(opener.requests) == 2, "刷新后的 TTL 内不该再发请求"
    policy.allowed(f"{ORIGIN}/y")
    assert len(opener.requests) == 2


def test_304_without_previous_entry_is_not_swallowed(tmp_path: Path) -> None:
    """★ 没有上一份可沿用时 304 不能被当成"沿用"（那会放行一切）。"""
    opener = _Opener([_http_error(304)])
    policy = _policy(tmp_path, opener, _Egress(), robots_fail_closed=True)
    # 304 不在 4xx/5xx 之内 ⇒ 走 fail_closed 收敛（拒绝），而不是"沿用不存在的策略"。
    assert policy.allowed(f"{ORIGIN}/x") is False
    assert policy.last_error is not None and policy.last_error["kind"] == "http"


def test_revalidation_credentials_survive_a_304(tmp_path: Path) -> None:
    """★ 304 响应通常不带 Last-Modified：凭据必须沿用，否则下一轮条件头会丢。"""
    first = _Response(
        b"User-agent: *\n", {"Cache-Control": "max-age=0", "ETag": '"v1"'},
    )
    opener = _Opener([first, _http_error(304, {"Cache-Control": "max-age=0"}), _Response(b"User-agent: *\n", {"Cache-Control": "max-age=0"})])
    policy = _policy(tmp_path, opener, _Egress(), robots_cache_ttl_seconds=0)
    policy.revalidation_floor = 0.0
    policy.allowed(f"{ORIGIN}/x")
    time.sleep(0.01)
    policy.allowed(f"{ORIGIN}/x")
    time.sleep(0.01)
    policy.allowed(f"{ORIGIN}/x")
    assert opener.requests[2]["if-none-match"] == '"v1"'


def test_changed_robots_after_expiry_takes_effect(tmp_path: Path) -> None:
    """★ 站点中途改了 Disallow：到期后必须生效（这正是重验证的意义）。"""
    first = _Response(b"User-agent: *\nDisallow: /\n", {"Cache-Control": "max-age=0"})
    second = _Response(b"User-agent: *\nDisallow: /private/\n", {"Cache-Control": "max-age=0"})
    opener = _Opener([first, second])
    policy = _policy(tmp_path, opener, _Egress(), robots_cache_ttl_seconds=0)
    policy.revalidation_floor = 0.0
    assert policy.allowed(f"{ORIGIN}/public") is False
    time.sleep(0.01)
    assert policy.allowed(f"{ORIGIN}/public") is True


def test_declarations_are_revalidated_too(tmp_path: Path) -> None:
    """★ 重验证后声明也要跟着更新（否则审计与交付物里留着过期声明）。"""
    first = _Response(
        b"Sitemap: https://site.test/old.xml\n", {"Cache-Control": "max-age=0"},
    )
    second = _Response(
        b"Sitemap: https://site.test/new.xml\n", {"Cache-Control": "max-age=0"},
    )
    opener = _Opener([first, second])
    policy = _policy(tmp_path, opener, _Egress(), robots_cache_ttl_seconds=0)
    policy.revalidation_floor = 0.0
    policy.allowed(f"{ORIGIN}/x")
    assert policy.sitemaps_for(f"{ORIGIN}/x") == ("https://site.test/old.xml",)
    time.sleep(0.01)
    policy.allowed(f"{ORIGIN}/x")
    assert policy.sitemaps_for(f"{ORIGIN}/x") == ("https://site.test/new.xml",)


@pytest.mark.parametrize("path,expected", [
    ("/good/p", True),
    ("/good/no", False),
    ("/unmentioned", False),
    ("/good/p?x=1", False),
    ("/good/p#frag", False),
    ("/good/../no", False),
    ("/good/%2fno", False),
])
def test_robots_ranking_is_a_cache_only_positive_match(tmp_path: Path, path: str, expected: bool) -> None:
    body = b"User-agent: *\nAllow: /good/\nDisallow: /good/no\n"
    opener = _Opener([_Response(body, {})])
    policy = _policy(tmp_path, opener, _Egress())
    url = ORIGIN + path
    assert not policy.cached_explicitly_allows(url)
    assert not opener.requests and not policy._origin_locks
    assert policy.allowed(ORIGIN + "/good/p")
    assert policy.cached_explicitly_allows(url) is expected
    for other in ("http://site.test", "https://site.test:8080", "https://other.test",
                  "https://user@site.test", "https://[bad", "https://site.test:bad"):
        assert not policy.cached_explicitly_allows(other + "/good/p")
    assert len(opener.requests) == len(policy._origin_locks) == 1
    policy.enabled = False
    assert not policy.cached_explicitly_allows(ORIGIN + "/good/p")
    assert len(opener.requests) == 1


@pytest.mark.parametrize("code,closed", [(404, True), (503, False), (503, True)])
def test_robots_ranking_ignores_boolean_fallback(tmp_path: Path, code: int, closed: bool) -> None:
    opener = _Opener([_http_error(code)])
    policy = _policy(tmp_path, opener, _Egress(), robots_fail_closed=closed)
    url = ORIGIN + "/good/p"
    assert policy.allowed(url) is (code == 404 or not closed)
    assert not policy.cached_explicitly_allows(url)
    assert len(opener.requests) == 1


def test_robots_ranking_does_not_revalidate_or_reuse_expired_allow(tmp_path: Path) -> None:
    body = b"User-agent: *\nAllow: /\n"
    opener = _Opener([_Response(body, {"Cache-Control": "max-age=0", "ETag": '"v1"'}),
                      _Response(b"User-agent: *\nDisallow: /good/\n", {})])
    policy = _policy(tmp_path, opener, _Egress())
    policy.revalidation_floor = 0
    url = ORIGIN + "/good/p"
    assert policy.allowed(url)
    assert not policy.cached_explicitly_allows(url)
    assert len(opener.requests) == 1
    assert not policy.allowed(url)
    assert not policy.cached_explicitly_allows(url)
    assert len(opener.requests) == 2


@pytest.mark.parametrize("body", [
    b"", b"not a robots file", b"User-agent: *\nDisallow:\n",
    b"User-agent: Other\nAllow: /\n",
    b"User-agent: OmniCrawler\nAllow: /other/\n\nUser-agent: *\nAllow: /\n",
])
def test_robots_ranking_never_uses_implicit_access(tmp_path: Path, body: bytes) -> None:
    opener = _Opener([_Response(body, {})])
    policy = _policy(tmp_path, opener, _Egress(), user_agent="OmniCrawler/2.0")
    url = ORIGIN + "/good/p"
    assert policy.allowed(url)
    assert not policy.cached_explicitly_allows(url)
    assert len(opener.requests) == 1


@pytest.mark.parametrize("headers", [
    {"Cache-Control": "max-age=0"}, {"Cache-Control": "private, no-store"},
    {"Cache-Control": "no-cache"}, {"Age": "25"},
])
def test_robots_ranking_rejects_unproven_freshness(tmp_path: Path, headers: dict[str, str]) -> None:
    opener = _Opener([_Response(b"User-agent: *\nAllow: /\n", headers)])
    policy = _policy(tmp_path, opener, _Egress())
    assert policy.allowed(ORIGIN + "/good")
    assert not policy.cached_explicitly_allows(ORIGIN + "/good")
    assert len(opener.requests) == 1


@pytest.mark.parametrize("relaxed", ["ua", "redirect", "partial", "fail_open", "changed"])
def test_robots_ranking_needs_intact_evidence(tmp_path: Path, relaxed: str, monkeypatch) -> None:
    response = _Response(b"User-agent: *\nAllow: /\n", {})
    if relaxed == "redirect":
        response.url = "https://other.test/robots.txt"
    if relaxed == "partial":
        response.status = 206
    opener = _Opener([response])
    policy = _policy(tmp_path, opener, _Egress(), robots_fail_closed=relaxed != "fail_open")
    assert policy.allowed(ORIGIN + "/good")
    if relaxed == "ua":
        policy.user_agent = "Different"
    if relaxed == "changed":
        def evict(*args):
            policy._cache.pop(ORIGIN)
            return True
        monkeypatch.setattr(policy._cache[ORIGIN].policy, "explicitly_allows", evict)
    assert not policy.cached_explicitly_allows(ORIGIN + "/good")
    assert len(opener.requests) == 1


@pytest.mark.parametrize("second", ["304", "different", "truncated"])
def test_verified_revalidation_needs_a_complete_direct_200(tmp_path: Path, second: str) -> None:
    body = b"User-agent: *\nAllow: /\n"
    headers = {"Content-Type": "text/plain", "Content-Length": str(len(body)), "ETag": '"v1"'}
    repeated = _Response(body[:-1] if second == "truncated" else body, headers)
    if second == "different":
        repeated.url = f"{ORIGIN}/elsewhere"
    opener = _Opener([_Response(body, headers), _http_error(304) if second == "304" else repeated])
    policy = _policy(tmp_path, opener, _Egress(), max_redirects=0, auto_browser_fallback=False,
                     robots_require_verified_response=True, retries=0, robots_cache_ttl_seconds=0)
    assert policy.allowed(f"{ORIGIN}/items")
    assert not policy.allowed(f"{ORIGIN}/items")
    assert len(opener.requests) == 2 and "if-none-match" not in opener.requests[1]


@pytest.mark.parametrize("freshness", [
    {"Cache-Control": "max-age=0"}, {"Cache-Control": "max-age=1"},
    {"Cache-Control": "max-age=60", "Age": "59"}, {"Cache-Control": "no-cache"},
    {"Cache-Control": "private, no-store"}, {"Expires": "Fri, 01 Jan 1999 00:00:00 GMT"},
    {"Cache-Control": "max-age=3600"}, {},
])
def test_verified_robots_permission_is_single_use(tmp_path, freshness, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    body = b"User-agent: *\nAllow: /\n"
    headers = {"Content-Type": "text/plain", "Content-Length": str(len(body)), "ETag": '"v1"', **freshness}
    opener = _Opener([_Response(body, headers), _http_error(404)])
    policy = _policy(tmp_path, opener, _Egress(), max_redirects=0, auto_browser_fallback=False,
                     robots_require_verified_response=True, retries=0)
    url = ORIGIN + "/items"
    assert policy.allowed(url)
    now[0] += 2
    assert not policy.allowed(url)
    assert not policy.cached_explicitly_allows(url)
    assert len(opener.requests) == 2 and "if-none-match" not in opener.requests[1]


def test_verified_robots_changed_rules_apply_immediately(tmp_path):
    def response(rule: bytes) -> _Response:
        body = b"User-agent: *\n" + rule + b"\n"
        return _Response(body, {"Content-Type": "text/plain", "Content-Length": str(len(body))})

    opener = _Opener([response(b"Allow: /"), response(b"Disallow: /items")])
    policy = _policy(tmp_path, opener, _Egress(), max_redirects=0, auto_browser_fallback=False,
                     robots_require_verified_response=True, retries=0)
    assert policy.allowed(ORIGIN + "/first")
    assert not policy.allowed(ORIGIN + "/items")
    assert len(opener.requests) == 2
    assert ORIGIN not in policy._cache
