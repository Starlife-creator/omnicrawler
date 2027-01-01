"""Scheduled Playwright pool: lazy workers, session affinity and bounded reuse."""
from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from omnicrawler.core.config import load_config
from omnicrawler.core.models import CrawlRequest
from omnicrawler.fetching.browser_pool import ScheduledPlaywrightPool
from omnicrawler.security.policy import NetworkTargetPolicy


class _FakePlaywright:
    def __enter__(self):
        return object()

    def __exit__(self, *args):
        return None


class _FakeBrowser:
    def __init__(self, number: int):
        self.number = number
        self.connected = True
        self.closed = False

    def is_connected(self) -> bool:
        return self.connected

    def close(self) -> None:
        self.closed = True
        self.connected = False


class _Handler:
    def __init__(self, hold_markers=()):
        self.hold_markers = tuple(hold_markers)
        self.started = threading.Event()
        self.release = threading.Event()
        self.calls: list[dict] = []
        self.lock = threading.Lock()

    def __call__(self, browser, contexts, task):
        url = task.request.url
        with self.lock:
            self.calls.append({"url": url, "account": task.request.meta.get("account"),
                               "thread": threading.current_thread().name, "browser": browser.number})
        if any(marker in url for marker in self.hold_markers):
            self.started.set()
            self.release.wait(5.0)
        if url.endswith("crash"):
            browser.connected = False
        task.result = {"url": url, "thread": threading.current_thread().name, "browser": browser.number}
        task.done.set()


def _pool(tmp_path: Path, size: int = 2) -> ScheduledPlaywrightPool:
    path = tmp_path / "task.yaml"
    path.write_text(
        "project: {name: scheduler, workspace: work}\n"
        "source: {kind: static_html, seeds: [https://example.org/]}\n"
        "browser: {engine: playwright, headless: true, pool_size: 2, pool_scheduler: scheduled}\n",
        encoding="utf-8",
    )
    config = load_config(path)
    pool = ScheduledPlaywrightPool(config, NetworkTargetPolicy(config), size, egress=object())
    pool._playwright_factory = lambda: _FakePlaywright()
    launched: list[_FakeBrowser] = []

    def launch(_playwright):
        browser = _FakeBrowser(len(launched) + 1)
        launched.append(browser)
        return browser

    pool._launch_scheduled_browser = launch  # type: ignore[method-assign]
    pool._launched = launched  # type: ignore[attr-defined]
    return pool


def _request(path: str, account: str = "a") -> CrawlRequest:
    return CrawlRequest(f"https://example.org/{path}", meta={"account": account})


def _wait_for(predicate, timeout: float = 5.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def _thread_fetch(pool, request, result: list) -> None:
    try:
        result.append(pool.fetch(request))
    except BaseException as exc:  # noqa: BLE001 - test captures the caller-visible outcome
        result.append(exc)


def test_lazy_worker_and_same_session_affinity(tmp_path: Path) -> None:
    pool = _pool(tmp_path, 2)
    try:
        handler = _Handler(("hold",))
        pool._handle_task = handler  # type: ignore[method-assign]
        assert pool.stats()["workers_started"] == 0
        first: list = []
        output = threading.Thread(target=_thread_fetch, args=(pool, _request("hold"), first))
        output.start()
        assert handler.started.wait(5.0)
        second: list = []
        queued = threading.Thread(target=_thread_fetch, args=(pool, _request("after"), second))
        queued.start()
        assert _wait_for(lambda: pool.stats()["workers_started"] == 1)
        time.sleep(0.2)
        assert pool.stats()["workers_started"] == 1
        assert pool.stats()["browsers_started"] == 1
        handler.release.set()
        output.join(5.0)
        queued.join(5.0)
        assert not output.is_alive() and not queued.is_alive()
        assert isinstance(first[0], dict) and isinstance(second[0], dict)
        assert first[0]["thread"] == second[0]["thread"]
        assert first[0]["browser"] == second[0]["browser"] == 1
        assert [call["url"].rsplit("/", 1)[-1] for call in handler.calls] == ["hold", "after"]
    finally:
        pool.close()


def test_new_session_spawns_second_worker_while_first_is_busy(tmp_path: Path) -> None:
    pool = _pool(tmp_path, 2)
    try:
        handler = _Handler(("hold",))
        pool._handle_task = handler  # type: ignore[method-assign]
        first: list = []
        output = threading.Thread(target=_thread_fetch, args=(pool, _request("hold", "a"), first))
        output.start()
        assert handler.started.wait(5.0)
        second = pool.fetch(_request("other", "b"))
        assert isinstance(second, dict)
        assert pool.stats()["workers_started"] == 2
        assert pool.stats()["browsers_started"] == 2
        assert second["browser"] == 2
        handler.release.set()
        output.join(5.0)
        assert isinstance(first[0], dict)
        assert first[0]["thread"] != second["thread"]
    finally:
        pool.close()


def test_waiting_tasks_are_dispatched_in_enqueue_order(tmp_path: Path) -> None:
    pool = _pool(tmp_path, 1)
    try:
        handler = _Handler(("hold",))
        pool._handle_task = handler  # type: ignore[method-assign]
        first: list = []
        output = threading.Thread(target=_thread_fetch, args=(pool, _request("hold", "a"), first))
        output.start()
        assert handler.started.wait(5.0)
        first_wait: list = []
        one = threading.Thread(target=_thread_fetch, args=(pool, _request("first", "x"), first_wait))
        one.start()
        assert _wait_for(lambda: pool.stats()["waiting_tasks"] == 1)
        second_wait: list = []
        two = threading.Thread(target=_thread_fetch, args=(pool, _request("second", "y"), second_wait))
        two.start()
        assert _wait_for(lambda: pool.stats()["waiting_tasks"] == 2)
        handler.release.set()
        output.join(5.0)
        one.join(5.0)
        two.join(5.0)
        assert [call["url"].rsplit("/", 1)[-1] for call in handler.calls] == ["hold", "first", "second"]
        assert isinstance(first_wait[0], dict) and isinstance(second_wait[0], dict)
    finally:
        pool.close()


def test_idle_worker_retires_and_next_fetch_spawns(tmp_path: Path) -> None:
    pool = _pool(tmp_path, 1)
    try:
        pool._handle_task = _Handler()  # type: ignore[method-assign]
        pool._idle_seconds = 0.15
        assert isinstance(pool.fetch(_request("one")), dict)
        assert _wait_for(lambda: pool.stats()["workers_live"] == 0 and pool.stats()["idle_retired"] >= 1)
        assert isinstance(pool.fetch(_request("two")), dict)
        assert pool.stats()["workers_started"] >= 2
        assert pool.stats()["browsers_started"] >= 2
    finally:
        pool.close()


def test_max_tasks_recycles_browser_before_next_fetch(tmp_path: Path) -> None:
    pool = _pool(tmp_path, 1)
    try:
        pool._handle_task = _Handler()  # type: ignore[method-assign]
        pool._max_tasks = 1
        first = pool.fetch(_request("one"))
        second = pool.fetch(_request("two"))
        assert isinstance(first, dict) and isinstance(second, dict)
        assert pool.stats()["browsers_started"] == 2
        assert first["browser"] != second["browser"]
        assert pool._launched[0].closed  # type: ignore[attr-defined]
    finally:
        pool.close()


def test_dead_browser_is_rebuilt_for_next_task(tmp_path: Path) -> None:
    pool = _pool(tmp_path, 1)
    try:
        pool._handle_task = _Handler()  # type: ignore[method-assign]
        first = pool.fetch(_request("crash"))
        second = pool.fetch(_request("after"))
        assert isinstance(first, dict) and isinstance(second, dict)
        assert first["browser"] != second["browser"]
        assert pool.stats()["browsers_started"] == 2
        assert pool.stats()["browser_restarts"] == 1
    finally:
        pool.close()


def test_timeout_discards_before_worker_returns_to_queue(tmp_path: Path) -> None:
    pool = _pool(tmp_path, 1)
    try:
        handler = _Handler(("slow",))
        pool._handle_task = handler  # type: ignore[method-assign]
        pool._fetch_timeout = lambda: 0.05  # type: ignore[method-assign]
        with pytest.raises(TimeoutError):
            pool.fetch(_request("slow"))
        handler.release.set()
        assert isinstance(pool.fetch(_request("after")), dict)
        assert pool.stats()["tasks_discarded"] == 1
        assert pool.stats()["tasks_completed"] == 1
    finally:
        pool.close()


class _CrashOnceHandler:
    def __init__(self):
        self.calls = 0
        self.lock = threading.Lock()

    def __call__(self, browser, contexts, task):
        with self.lock:
            self.calls += 1
            number = self.calls
        if number == 1:
            browser.connected = False
            task.error = RuntimeError("TargetClosedError")
        else:
            task.result = {"browser": browser.number, "call": number}
        task.done.set()


def test_dead_browser_error_is_retried_once_inside_one_fetch(tmp_path: Path) -> None:
    pool = _pool(tmp_path, 1)
    try:
        handler = _CrashOnceHandler()
        pool._handle_task = handler  # type: ignore[method-assign]
        result = pool.fetch(_request("retry"))
        assert result["call"] == 2 and result["browser"] == 2
        assert pool.stats()["tasks_completed"] == 1
        assert pool.stats()["browsers_started"] == 2
    finally:
        pool.close()
