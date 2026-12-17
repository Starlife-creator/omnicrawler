from __future__ import annotations

import sys
import threading
from types import ModuleType, SimpleNamespace

import pytest

from omnicrawler.core.config import load_config
from omnicrawler.core.errors import EgressDisabledError, TaskQuotaExhaustedError, TaskStoppedError
from omnicrawler.core.models import CrawlRequest
from omnicrawler.fetching import browser_pool
from omnicrawler.fetching.browser_fetcher import BrowserFetcher
from omnicrawler.fetching.browser_pool import PlaywrightPool
from omnicrawler.security.egress import EgressBroker


class _OnlyPageBoundaryError(Exception):
    """Opaque page-construction sentinel: no navigation or rendering follows."""


@pytest.mark.parametrize(
    ("case", "stopped"),
    [
        ("late_context", TaskQuotaExhaustedError),
        ("task_revoked_in_context", TaskStoppedError),
        ("global_revoked_in_context", EgressDisabledError),
        ("owned_on_time", _OnlyPageBoundaryError),
        ("default_shared", _OnlyPageBoundaryError),
    ],
)
def test_only_owned_start_rechecks_after_context_before_page(tmp_path, monkeypatch, case, stopped):
    task = tmp_path / "task.yaml"
    task.write_text(
        "project: {name: owned, root: '.', workspace: work}\n"
        "source: {kind: browser, seeds: [https://owned.invalid/]}\n"
        "browser: {chromium_sandbox: true, pool_size: 1}\n"
        "egress: {maximum_runtime_seconds: 10, maximum_requests: 1}\n",
        encoding="utf-8",
    )
    config = load_config(task)
    owned = case != "default_shared"
    if owned:
        config.section("browser")["startup_budget"] = "owned-egress-v1"
    monkeypatch.setattr(EgressBroker, "_global_disabled", threading.Event())
    fetcher = BrowserFetcher(config)
    request = CrawlRequest("https://owned.invalid/")
    deadline = fetcher.egress.runtime_deadline
    assert deadline is not None
    now = [deadline - 0.75]
    monkeypatch.setattr(browser_pool, "time", SimpleNamespace(monotonic=lambda: now[0]))
    events = []

    class ContextDouble:
        def new_page(self):
            events.append("page")
            raise _OnlyPageBoundaryError()

        def close(self):
            events.append("context_close")

    class BrowserDouble:
        def new_context(self, **options):
            assert options["service_workers"] == "block"
            assert "storage_state" not in options and "proxy" not in options
            events.append("context_return")
            if case == "late_context":
                now[0] = deadline + 0.25
            elif case == "task_revoked_in_context":
                fetcher.egress.disconnect_task()
            elif case == "global_revoked_in_context":
                EgressBroker.emergency_disconnect_all()
            return ContextDouble()

        def close(self):
            events.append("browser_close")

    def launch(**options):
        assert options.get("timeout") == 750 and options.get("chromium_sandbox") is True
        events.append("launch")
        return BrowserDouble()

    class DriverDouble:
        def __enter__(self):
            events.append("driver_enter")
            return SimpleNamespace(chromium=SimpleNamespace(launch=launch))

        def __exit__(self, *exc):
            events.append("driver_close")

    pkg, api = ModuleType("playwright"), ModuleType("playwright.sync_api")
    pkg.sync_api = api
    api.sync_playwright = DriverDouble
    monkeypatch.setitem(sys.modules, "playwright", pkg)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", api)

    class SharedExisting:
        """Use the unchanged real shared rendering entry, without starting its worker thread."""

        def fetch(self, this_request):
            assert not owned
            events.append("shared_fetch")
            renderer = PlaywrightPool(config, fetcher.target_policy, 0, fetcher.egress)
            return renderer._render(BrowserDouble(), {}, this_request)

        def close(self):
            pytest.fail("not owned by the fixture")

    existing = SharedExisting()
    fetcher._playwright_pool = existing
    try:
        with pytest.raises(stopped):
            fetcher._playwright(request)
        assert fetcher._playwright_pool is existing
        assert fetcher.egress.snapshot().requests == 0
    finally:
        fetcher._playwright_pool = None
        fetcher.close()

    if owned:
        assert events == ["driver_enter", "launch", "context_return"] + (
            ["page"] if case == "owned_on_time" else []
        ) + ["context_close", "browser_close", "driver_close"]
    else:
        assert events == ["shared_fetch", "context_return", "page"]
