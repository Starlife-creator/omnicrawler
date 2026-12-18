"""Exercise actual BrowserFetcher handoff with an inert, owned BiDi/driver fixture."""
from __future__ import annotations

import json
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from omnicrawler.core.config import load_config
from omnicrawler.core.errors import TaskQuotaExhaustedError
from omnicrawler.core.models import CrawlRequest
from omnicrawler.fetching.browser_fetcher import BrowserFetcher

PAGE = "http://127.0.0.1:1/owned-page"
CHILD = "http://127.0.0.1:1/owned-child"


@pytest.mark.parametrize("case", ["already-expired", "admitted-child", "before-deadline", "legacy-default"])
def test_selenium_uses_owned_deadline_only_for_explicit_native_chromium(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    webdriver = pytest.importorskip("selenium.webdriver")
    psutil = pytest.importorskip("psutil")
    config_path = tmp_path / "task.json"
    config_path.write_text(json.dumps({
        "project": {"name": "synthetic-selenium-deadline", "root": ".", "workspace": "work"},
        "source": {"kind": "browser", "seeds": [PAGE]},
        "http": {"delay_seconds": 0, "selenium_watchdog_seconds": 5},
        "browser": {"engine": "selenium", "headless": True, "selenium_fallback_engine": "playwright"},
    }), encoding="utf-8")
    config = load_config(config_path)
    done = threading.Event()
    events: list[tuple[str, object]] = []
    ready = {"type": "success", "result": {"type": "string",
             "value": json.dumps([PAGE, "<html>owned data</html>", "complete"])}}
    fake_pid = 2147483647
    previous = tmp_path / "previous.csv"
    previous.write_bytes(b"id\nA\n")

    def stop_service() -> None:
        events.append(("stop-owned", fake_pid))
        done.set()

    def owned_process(pid: int) -> SimpleNamespace:
        assert pid == fake_pid
        return SimpleNamespace(children=lambda *, recursive: [])

    class Network:
        def add_request_handler(self, event, callback) -> None:
            assert event == "before_request"
            self.callback = callback

    class Driver:
        service = SimpleNamespace(process=SimpleNamespace(pid=fake_pid), stop=stop_service)
        command_executor = SimpleNamespace(client_config=SimpleNamespace(websocket_timeout=10))
        current_window_handle = "synthetic-owned-window"

        def __init__(self) -> None:
            self.network = Network()
            self.browsing_context = SimpleNamespace(navigate=self.navigate)
            self.script = SimpleNamespace(evaluate=self.evaluate)

        def set_page_load_timeout(self, _seconds: float) -> None:
            pass

        def navigate(self, **kwargs) -> None:
            assert kwargs == {"context": self.current_window_handle, "url": PAGE, "wait": "complete"}
            for url in (PAGE, CHILD):
                self.network.callback(SimpleNamespace(
                    url=url, headers={}, continue_request=lambda url=url: events.append(("handed", url)),
                    fail=lambda: pytest.fail("the inert fixture is already admitted"),
                ))
            if case == "admitted-child":
                assert done.wait(2.5), "ordinary driver watchdog did not expire in the fixture window"
                raise ConnectionError("owned synthetic driver closed")

        def evaluate(self, **_kwargs) -> dict:
            events.append(("dom", PAGE))
            return ready

        def quit(self) -> None:
            events.append(("quit", fake_pid))

    def launch(**_kwargs) -> Driver:
        events.append(("driver", fake_pid))
        return Driver()

    @contextmanager
    def task_request(*_args, **_kwargs):
        yield

    class Broker:
        runtime_deadline: float | None = None
        maximum_requests = None
        maximum_bytes = None
        request = staticmethod(task_request)

        def authorize(self, url: str, *, count_request: bool = True, **_kwargs) -> None:
            if count_request:
                events.append(("admitted", url))

        def record_response(self, count: int, *, url: str) -> None:
            events.append(("record", url))

        def record_success(self, _url: str) -> None:
            pass

        def record_failure(self, *_args, **_kwargs) -> None:
            pass

        def require_request_headroom(self, url: str, *, purpose: str) -> None:
            if self.runtime_deadline is not None and time.monotonic() >= self.runtime_deadline:
                raise TaskQuotaExhaustedError("网络运行时间预算已用尽")

    monkeypatch.setattr(psutil, "Process", owned_process)
    monkeypatch.setattr(webdriver, "Chrome", launch)
    broker = Broker()
    if case != "legacy-default":
        offset = {"already-expired": -1.0, "admitted-child": 0.65, "before-deadline": 4.0}[case]
        broker.runtime_deadline = time.monotonic() + offset
    fetcher = BrowserFetcher(config, limiter=SimpleNamespace(wait=lambda _url: None))
    fetcher.egress = broker
    monkeypatch.setattr(fetcher, "_playwright", lambda *_args: pytest.fail("deadline fell back to a second browser"))
    request = CrawlRequest(PAGE, render=True)
    if case in {"already-expired", "admitted-child"}:
        with pytest.raises(TaskQuotaExhaustedError, match="网络运行时间预算"):
            fetcher.fetch(request)
        assert not any(event in {"dom", "record", "quit"} for event, _ in events)
        if case == "already-expired":
            assert events == []
        else:
            assert ("admitted", CHILD) in events and ("handed", CHILD) in events
            assert events.index(("handed", CHILD)) < events.index(("stop-owned", fake_pid))
    else:
        result = fetcher.fetch(request)
        assert result.body == b"<html>owned data</html>"
        assert ("record", PAGE) in events and ("quit", fake_pid) in events
        assert not done.is_set()
    assert previous.read_bytes() == b"id\nA\n"
