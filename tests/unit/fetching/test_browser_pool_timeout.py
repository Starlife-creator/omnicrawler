"""S2.5.11：browser pool 超时后任务丢弃 + context 资源释放。"""

from __future__ import annotations

import queue
import threading
from pathlib import Path

import pytest

from omnicrawler.core.config import load_config
from omnicrawler.core.models import CrawlRequest
from omnicrawler.fetching.browser_fetcher import PlaywrightPool, _PoolTask


def _config(tmp_path: Path) -> Path:
    config_path = tmp_path / "task.yaml"
    config_path.write_text(
        "project: {name: s2511, workspace: work}\n"
        "source: {kind: static_html, seeds: [https://example.org/]}\n",
        encoding="utf-8",
    )
    return config_path


class _FakeContext:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


def _pool(tmp_path: Path, monkeypatch) -> PlaywrightPool:
    pool = object.__new__(PlaywrightPool)
    pool.config = load_config(_config(tmp_path))
    pool._queues = [queue.Queue()]
    pool._lock = threading.Lock()
    pool._closed = False
    pool._counter = 0
    monkeypatch.setattr(pool, "_fetch_timeout", lambda: 0.05)
    return pool


def test_fetch_timeout_marks_task_discarded(tmp_path: Path, monkeypatch) -> None:
    pool = _pool(tmp_path, monkeypatch)
    with pytest.raises(TimeoutError):
        pool.fetch(CrawlRequest("https://example.org/"))
    task = pool._queues[0].get_nowait()
    assert task.discarded.is_set()


def test_discarded_task_is_not_rendered(tmp_path: Path, monkeypatch) -> None:
    pool = _pool(tmp_path, monkeypatch)
    rendered: list[str] = []
    monkeypatch.setattr(pool, "_render", lambda *_a, **_k: rendered.append("x") or None)
    task = _PoolTask(CrawlRequest("https://example.org/"), threading.Event())
    task.discarded.set()
    pool._handle_task(object(), {}, task)
    assert rendered == []
    assert task.error is not None
    assert "丢弃" in str(task.error)
    assert task.done.is_set()


def test_render_completed_then_discarded_releases_context(tmp_path: Path, monkeypatch) -> None:
    pool = _pool(tmp_path, monkeypatch)
    request = CrawlRequest("https://example.org/")
    key = pool._context_key(request)
    ctx = _FakeContext()
    contexts: dict = {key: ctx}
    task = _PoolTask(request, threading.Event())

    def _fake_render(_browser, _contexts, _request, **_kwargs):
        # 渲染期间调用方超时标记丢弃
        task.discarded.set()
        return "result"

    monkeypatch.setattr(pool, "_render", _fake_render)
    pool._handle_task(object(), contexts, task)
    assert task.done.is_set()
    assert key not in contexts
    assert ctx.closed


def test_render_error_propagates_to_task(tmp_path: Path, monkeypatch) -> None:
    pool = _pool(tmp_path, monkeypatch)

    def _boom(*_a, **_k):
        raise RuntimeError("boom")

    monkeypatch.setattr(pool, "_render", _boom)
    task = _PoolTask(CrawlRequest("https://example.org/"), threading.Event())
    pool._handle_task(object(), {}, task)
    assert isinstance(task.error, RuntimeError)
    assert task.done.is_set()


def test_playwright_launch_args_reject_tls_disable(tmp_path: Path, monkeypatch) -> None:
    """B03-006：Playwright launch_args 含 --ignore-certificate-errors 必须被拒（不启动浏览器）。"""
    import sys
    import types

    config_path = tmp_path / "task.yaml"
    config_path.write_text(
        "project: {name: b306, workspace: work}\n"
        "source: {kind: browser, seeds: [https://example.org/]}\n"
        "browser: {launch_args: ['--ignore-certificate-errors']}\n",
        encoding="utf-8",
    )
    pool = object.__new__(PlaywrightPool)
    pool.config = load_config(config_path)
    pool._queues = [queue.Queue()]
    pool._lock = threading.Lock()
    pool._closed = False
    pool._counter = 0

    launched: list[dict] = []

    class _FakeSyncPW:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return None

        class Chromium:
            @staticmethod
            def launch(**kwargs):
                launched.append(kwargs)
                return object()

    fake = types.ModuleType("playwright")
    fake.sync_api = types.SimpleNamespace(sync_playwright=lambda: _FakeSyncPW())
    monkeypatch.setitem(sys.modules, "playwright", fake)

    work_queue = queue.Queue()
    work_queue.put(None)  # 立即退出 worker
    pool._worker(work_queue)
    assert launched == [], "含 --ignore-certificate-errors 的 launch_args 不应真正启动浏览器"




class _FakePage:
    """最小 page 替身：只实现 _render 会用到的方法。"""

    def __init__(
        self,
        *,
        goto_error: Exception | None = None,
        url: str = "https://example.org/final",
    ) -> None:
        self.goto_error = goto_error
        self.closed = False
        self.url = url
        self.waits: list[tuple[str | None, int | None]] = []

    def route(self, _pattern, _handler) -> None:
        return None

    def on(self, _event, _handler) -> None:
        return None

    def goto(self, _url, *, wait_until=None, timeout=None):
        self.waits.append((wait_until, timeout))
        if self.goto_error is not None:
            raise self.goto_error
        return type("_Resp", (), {"status": 200})()

    def content(self) -> str:
        return "<html><body>rendered</body></html>"

    def close(self) -> None:
        self.closed = True


class _FakePageContext:
    def __init__(self, page: _FakePage) -> None:
        self._page = page
        self.closed = False

    def new_page(self) -> _FakePage:
        return self._page

    def close(self) -> None:
        self.closed = True


class _FakeBrowser:
    """假 browser：每次 new_context 都给出同一个假 context（供重试路径使用）。"""

    def __init__(self, page: _FakePage) -> None:
        self._page = page

    def new_context(self, **_kwargs):
        return _FakePageContext(self._page)


class _FakeEgress:
    runtime_deadline: float | None = None

    def authorize(self, *_a, **_k) -> None:
        return None

    def record_response(self, *_a, **_k) -> None:
        return None


def _renderable_pool(tmp_path: Path, monkeypatch, page: _FakePage):
    pool = _pool(tmp_path, monkeypatch)
    pool.egress = _FakeEgress()
    saved: list[str] = []
    monkeypatch.setattr(pool, "_save_context", lambda _ctx, key: saved.append(key))
    request = CrawlRequest("https://example.org/")
    key = pool._context_key(request)
    contexts = {key: _FakePageContext(page)}
    return pool, request, contexts, saved


def test_wait_until_timeout_uses_loaded_dom(tmp_path: Path, monkeypatch) -> None:
    """wait_until 超时 ≠ 导航失败：应改用已加载 DOM 继续，而不是整页判失败。

    实测（scrapethissite 国家列表）：networkidle 永不静默 → Page.goto 超时 →
    旧实现视为抓取失败 → 整页 0 条记录。
    """
    page = _FakePage(goto_error=TimeoutError("Page.goto: Timeout 25000ms exceeded"))
    pool, request, contexts, saved = _renderable_pool(tmp_path, monkeypatch, page)

    result = pool._render(object(), contexts, request)

    assert result.body == b"<html><body>rendered</body></html>"
    assert result.status == 0  # goto 未返回 response，状态必须如实保持未知
    assert result.headers["x-omnicrawler-navigation-status"] == "timeout-dom-recovered"
    assert result.meta["navigation_timed_out"] is True
    assert page.waits and page.waits[0][0] == "networkidle"
    assert saved, "成功渲染后应保存 context 状态"


def test_non_timeout_goto_error_still_fails(tmp_path: Path, monkeypatch) -> None:
    """非超时异常（DNS / 证书 / 被拦截）必须照旧上抛，不被降级掩盖。"""
    page = _FakePage(goto_error=RuntimeError("net::ERR_NAME_NOT_RESOLVED"))
    pool, request, contexts, _saved = _renderable_pool(tmp_path, monkeypatch, page)

    # 重试的第 2 次也复用同一个假 page/context，最终仍抛原始类型异常
    with pytest.raises(RuntimeError):
        pool._render(_FakeBrowser(page), contexts, request)


@pytest.mark.parametrize("failed_url", ["about:blank", "chrome-error://chromewebdata/"])
def test_timeout_before_http_navigation_commit_still_fails(
    tmp_path: Path, monkeypatch, failed_url: str
) -> None:
    """超时时仍停在空白页或浏览器错误页，不能把其 DOM 伪装成成功响应。"""
    page = _FakePage(
        goto_error=TimeoutError("Page.goto: Timeout 25000ms exceeded"),
        url=failed_url,
    )
    pool, request, contexts, _saved = _renderable_pool(tmp_path, monkeypatch, page)

    with pytest.raises(TimeoutError):
        pool._render(_FakeBrowser(page), contexts, request)

@pytest.mark.parametrize("http_timeout", [25, 0, 0.0009])
def test_read_only_runtime_deadline_caps_navigation_without_dom_fallback(
    tmp_path: Path, monkeypatch, http_timeout: float,
) -> None:
    import time

    from omnicrawler.core.errors import TaskQuotaExhaustedError

    page = _FakePage(goto_error=TimeoutError("waiting until networkidle"))
    pool, request, contexts, saved = _renderable_pool(tmp_path, monkeypatch, page)
    monkeypatch.setattr(pool, "_fetch_timeout", lambda: 6)
    pool.egress.runtime_deadline = time.monotonic() + 0.5
    pool.config.section("http")["timeout_seconds"] = http_timeout

    with pytest.raises(TaskQuotaExhaustedError):
        pool._render(object(), contexts, request)

    assert len(page.waits) == 1 and 0 < page.waits[0][1] <= 500
    assert page.closed and not saved


def test_earlier_http_timeout_still_allows_dom_recovery(tmp_path: Path, monkeypatch) -> None:
    import time

    page = _FakePage(goto_error=TimeoutError("waiting until networkidle"))
    pool, request, contexts, saved = _renderable_pool(tmp_path, monkeypatch, page)
    monkeypatch.setattr(pool, "_fetch_timeout", lambda: 60)
    pool.egress.runtime_deadline = time.monotonic() + 45

    result = pool._render(object(), contexts, request)

    assert result.meta["navigation_timed_out"] is True
    assert result.status == 0 and saved


def test_submillisecond_runtime_budget_does_not_start_navigation(tmp_path: Path, monkeypatch) -> None:
    import time

    from omnicrawler.core.errors import TaskQuotaExhaustedError

    page = _FakePage()
    pool, request, contexts, saved = _renderable_pool(tmp_path, monkeypatch, page)
    monkeypatch.setattr(time, "monotonic", lambda: 120.0)
    pool.egress.runtime_deadline = 120.0005

    with pytest.raises(TaskQuotaExhaustedError):
        pool._render(object(), contexts, request)

    assert not page.waits and not saved


@pytest.mark.parametrize("case", [
    "expired", "driver_late", "launch_late", "positive", "default", "account", "global_revoked", "task_revoked",
])
def test_task_owned_playwright_startup_only_uses_its_live_budget(tmp_path, monkeypatch, case):
    import sys
    from types import ModuleType, SimpleNamespace

    from omnicrawler.core.errors import EgressDisabledError, TaskQuotaExhaustedError, TaskStoppedError
    from omnicrawler.fetching import browser_pool
    from omnicrawler.fetching.browser_fetcher import BrowserFetcher
    from omnicrawler.security.egress import EgressBroker

    path = tmp_path / "task.yaml"
    path.write_text(
        "project: {name: local, workspace: work}\n"
        "source: {kind: browser, seeds: [https://owned.invalid/]}\n"
        "browser: {chromium_sandbox: true, pool_size: 1}\n"
        "egress: {maximum_runtime_seconds: 10}\n",
        encoding="utf-8",
    )
    config = load_config(path)
    if case != "default":
        config.section("browser")["startup_budget"] = "owned-egress-v1"
    monkeypatch.setattr(EgressBroker, "_global_disabled", threading.Event())
    fetcher = BrowserFetcher(config)
    absolute = fetcher.egress.runtime_deadline
    assert absolute is not None
    now = [absolute + 1 if case == "expired" else absolute - 0.75]
    monkeypatch.setattr(browser_pool, "time", SimpleNamespace(monotonic=lambda: now[0]))
    events, options = [], []
    renderer_result = object()

    def launch(**kwargs):
        events.append("launch")
        options.append(kwargs)
        if case == "launch_late":
            now[0] = absolute + 1
        if case == "task_revoked":
            fetcher.egress.disconnect_task()
        return SimpleNamespace(close=lambda: events.append("browser_close"))

    class FakePlaywright:
        def __enter__(self):
            events.append("driver_enter")
            if case == "driver_late":
                now[0] = absolute + 1
            if case == "global_revoked":
                EgressBroker.emergency_disconnect_all()
            return SimpleNamespace(chromium=SimpleNamespace(launch=launch))

        def __exit__(self, *_args):
            events.append("driver_close")

    def render(*_args, **_kwargs):
        events.extend(("context", "page"))
        return renderer_result

    pkg, api = ModuleType("playwright"), ModuleType("playwright.sync_api")
    api.sync_playwright = FakePlaywright
    pkg.sync_api = api
    monkeypatch.setitem(sys.modules, "playwright", pkg)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", api)
    monkeypatch.setattr(PlaywrightPool, "_render", render)
    request = CrawlRequest("https://owned.invalid/")
    incompatible_pool = SimpleNamespace(
        fetch=lambda *_args: pytest.fail("opt-in touched an existing warm pool"),
        close=lambda: pytest.fail("opt-in closed an existing warm pool"),
    )
    if case == "positive":
        fetcher._playwright_pool = incompatible_pool
    if case == "account":
        request.meta["account"] = "synthetic"
    if case in {"global_revoked", "task_revoked"}:
        assert fetcher.egress.maximum_requests == 0
        fetcher.egress.require_request_headroom(request.url, purpose="browser")
    try:
        if case in {"positive", "default"}:
            assert fetcher._playwright(request) is renderer_result
        elif case == "account":
            with pytest.raises(ValueError, match="作用域"):
                fetcher._playwright(request)
        elif case in {"global_revoked", "task_revoked"}:
            with pytest.raises(EgressDisabledError if case == "global_revoked" else TaskStoppedError):
                fetcher._playwright(request)
        else:
            with pytest.raises(TaskQuotaExhaustedError):
                fetcher._playwright(request)
        if case != "default":
            assert fetcher._playwright_pool is (incompatible_pool if case == "positive" else None)
    finally:
        if case == "positive":
            fetcher._playwright_pool = None  # The sentinel is not owned by this fetcher.
        fetcher.close()

    expected = {
        "expired": [],
        "account": [],
        "driver_late": ["driver_enter", "driver_close"],
        "global_revoked": ["driver_enter", "driver_close"],
        "task_revoked": ["driver_enter", "launch", "browser_close", "driver_close"],
        "launch_late": ["driver_enter", "launch", "browser_close", "driver_close"],
        "positive": ["driver_enter", "launch", "context", "page", "browser_close", "driver_close"],
        "default": ["driver_enter", "launch", "context", "page", "browser_close", "driver_close"],
    }
    assert events == expected[case]
    if case in {"positive", "launch_late", "task_revoked"}:
        assert options[0]["timeout"] == 750
        assert options[0]["chromium_sandbox"] is True
    elif case == "default":
        assert "timeout" not in options[0]


@pytest.mark.parametrize("overrides", [None, {"startup_budget": True}, {"chromium_sandbox": False}, {"engine": "selenium"}])
def test_owned_startup_config_is_explicit_and_cannot_select_other_engine(tmp_path, overrides):
    import json

    from omnicrawler.fetching.browser_launch import require_owned_startup_budget

    task = tmp_path / "task.json"
    value = {
        "project": {"name": "owned", "workspace": "work"},
        "source": {"kind": "browser", "seeds": ["https://owned.invalid/"]},
        "browser": {"chromium_sandbox": True, "startup_budget": "owned-egress-v1", **(overrides or {})},
        "egress": {"maximum_runtime_seconds": 10},
    }
    task.write_text(json.dumps(value), encoding="utf-8")
    if overrides:
        with pytest.raises(ValueError):
            require_owned_startup_budget(load_config(task))
    else:
        assert require_owned_startup_budget(load_config(task))
