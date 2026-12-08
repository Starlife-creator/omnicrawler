"""S2.5.13：browser 配置代理 context 键修复。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from omnicrawler.core.config import load_config
from omnicrawler.core.models import CrawlRequest
from omnicrawler.fetching.browser_fetcher import PlaywrightPool
from omnicrawler.security.policy import NetworkTargetPolicy, PolicyBlockedError


def _config(tmp_path: Path, *, proxy: str = "") -> Path:
    config_path = tmp_path / "task.yaml"
    config_path.write_text(
        "project: {name: s2513, workspace: work}\n"
        "source: {kind: static_html, seeds: [https://example.org/]}\n"
        f"http: {{proxy: {proxy!r}}}\n",
        encoding="utf-8",
    )
    return config_path


def _pool(config_path: Path) -> PlaywrightPool:
    pool = object.__new__(PlaywrightPool)
    pool.config = load_config(config_path)
    # FINAL-S9：_new_context 现在会经 NetworkTargetPolicy 校验代理——生产路径
    # 由 __init__ 注入，测试桩同样注入真实策略以覆盖该校验。
    pool.target_policy = NetworkTargetPolicy(pool.config)
    # 离线测试：桩掉 DNS 钉扎解析（假域名无 A 记录），私网/方案等纯策略判定保留。
    pool.target_policy.approved_addresses = lambda host, port: (host, port)
    return pool


def test_new_context_uses_config_proxy(tmp_path: Path) -> None:
    pool = _pool(_config(tmp_path, proxy="http://user:pass@proxy.example:8080"))
    calls: dict = {}

    class _Browser:
        def new_context(self, **options):
            calls.update(options)
            return SimpleNamespace()

    request = CrawlRequest("https://example.org/")
    pool._new_context(_Browser(), pool._context_key(request), request)
    assert calls["proxy"] == {"server": "http://proxy.example:8080", "username": "user", "password": "pass"}


def test_new_context_preserves_declared_viewport(tmp_path: Path) -> None:
    pool = _pool(_config(tmp_path))
    pool.config.section("browser")["viewport"] = {"width": 1280, "height": 800}
    calls: dict = {}

    class Browser:
        def new_context(self, **options):
            calls.update(options)
            return SimpleNamespace()

    request = CrawlRequest("https://example.org/")
    pool._new_context(Browser(), pool._context_key(request), request)
    assert calls["viewport"] == {"width": 1280, "height": 800}


@pytest.mark.parametrize("viewport", [{"width": True, "height": 800}, {"width": 0, "height": 800}, {"width": 20000, "height": 800}, {"width": 1280}])
def test_new_context_rejects_invalid_viewport(tmp_path: Path, viewport) -> None:
    pool = _pool(_config(tmp_path))
    pool.config.section("browser")["viewport"] = viewport
    request = CrawlRequest("https://example.org/")
    with pytest.raises(ValueError, match="viewport"):
        pool._new_context(SimpleNamespace(), pool._context_key(request), request)


def test_new_context_meta_proxy_overrides_config(tmp_path: Path) -> None:
    pool = _pool(_config(tmp_path, proxy="http://config-proxy.example:8080"))
    calls: dict = {}

    class _Browser:
        def new_context(self, **options):
            calls.update(options)
            return SimpleNamespace()

    request = CrawlRequest(
        "https://example.org/", meta={"proxy": "http://meta-proxy.example:8080"}
    )
    pool._new_context(_Browser(), pool._context_key(request), request)
    assert calls["proxy"] == {"server": "http://meta-proxy.example:8080"}


def test_context_key_distinguishes_config_proxy(tmp_path: Path) -> None:
    pool = _pool(_config(tmp_path, proxy="http://proxy.example:8080"))
    request = CrawlRequest("https://example.org/")
    assert pool._context_key(request) == "default|http://proxy.example:8080"


def test_new_context_without_proxy_sets_none(tmp_path: Path) -> None:
    pool = _pool(_config(tmp_path))
    calls: dict = {}

    class _Browser:
        def new_context(self, **options):
            calls.update(options)
            return SimpleNamespace()

    request = CrawlRequest("https://example.org/")
    pool._new_context(_Browser(), pool._context_key(request), request)
    assert "proxy" not in calls


def test_new_context_meta_proxy_blocked_by_policy(tmp_path: Path) -> None:
    """FINAL-S9：meta 注入的代理必须过 NetworkTargetPolicy——私网代理被拒。"""
    pool = _pool(_config(tmp_path))

    class _Browser:
        def new_context(self, **options):  # pragma: no cover - 不应到达
            raise AssertionError("策略拦截后不应创建 context")

    request = CrawlRequest(
        "https://example.org/", meta={"proxy": "http://127.0.0.1:9999"}
    )
    with pytest.raises(PolicyBlockedError):
        pool._new_context(_Browser(), pool._context_key(request), request)


def test_config_local_proxy_allowed_with_allow_private_network(tmp_path: Path) -> None:
    """本地网关代理（clash/v2ray 形态）+ allow_private_network=true → 放行。

    浏览器路径与 http/async 引擎同一 stance：代理=网络目标、过策略；
    私网代理的合法逃生口是 http.allow_private_network（三引擎通用），
    本测试钉住该开关在浏览器路径同样生效。
    """
    config_path = tmp_path / "task.yaml"
    config_path.write_text(
        "project: {name: s2513, workspace: work}\n"
        "source: {kind: static_html, seeds: [https://example.org/]}\n"
        'http: {proxy: "http://127.0.0.1:7890", allow_private_network: true}\n',
        encoding="utf-8",
    )
    pool = object.__new__(PlaywrightPool)
    pool.config = load_config(config_path)
    pool.target_policy = NetworkTargetPolicy(pool.config)

    calls: dict = {}

    class _Browser:
        def new_context(self, **options):
            calls.update(options)
            return SimpleNamespace()

    request = CrawlRequest("https://example.org/")
    pool._new_context(_Browser(), pool._context_key(request), request)
    assert calls["proxy"] == {"server": "http://127.0.0.1:7890"}


def test_explicit_yaml_null_is_the_same_as_no_proxy(tmp_path: Path) -> None:
    path = tmp_path / "task.yaml"
    path.write_text("source: {kind: static_html, seeds: ['https://example.invalid/']}\nhttp: {proxy: null}\n")
    pool = _pool(path)
    options = {}
    browser = SimpleNamespace(new_context=lambda **kw: options.update(kw))
    request = CrawlRequest("https://example.invalid/")
    key = pool._context_key(request)
    assert key.endswith("|")
    pool._new_context(browser, key, request)
    assert "proxy" not in options
