from __future__ import annotations

from types import SimpleNamespace

import pytest

from omnicrawler.core.config import AppConfig
from omnicrawler.core.models import CrawlRequest, FetchResult
from omnicrawler.pipeline._fetch import _PipelineFetch
from omnicrawler.services.metrics import RunMetrics
from omnicrawler.state import StateStore


@pytest.fixture
def state(tmp_path):
    with StateStore(tmp_path / "state.sqlite") as store:
        yield store


@pytest.mark.parametrize("enabled", [True, False])
def test_production_escalation_preserves_reason_and_http_cost(tmp_path, enabled, state):
    pipeline = _PipelineFetch()
    pipeline.config = AppConfig(tmp_path / "c.yaml", tmp_path, {
        "source": {"kind": "crawl"},
        "http": {"auto_browser_fallback": enabled},
    }, tmp_path)
    pipeline._auth_provider = None
    pipeline._emit = lambda *_args, **_kwargs: []
    pipeline.scope = SimpleNamespace(allowed=lambda *_args: (True, ""))
    pipeline.robots = SimpleNamespace(allowed=lambda *_args: True)
    pipeline.metrics = RunMetrics()
    pipeline.state = state
    run_id = state.start_run("test", str(tmp_path / "c.yaml"))
    calls = []
    body = b'<div id="root"></div><script></script><script></script><script></script>'

    def fetch(name, request):
        calls.append(name)
        return FetchResult(request, request.url, 200, {"content-type": "text/html"},
                           body if name == "http" else b"<p>Delivered record</p>",
                           0.25 if name == "http" else 0.75)

    pipeline._thread_fetcher = lambda name: SimpleNamespace(fetch=lambda request: fetch(name, request))
    result = pipeline._fetch_checked(run_id, CrawlRequest("https://example.test/"))
    assert calls == (["http", "browser"] if enabled else ["http"])
    snapshot = pipeline.metrics.snapshot()
    decisions = [row for row in snapshot["counters"] if row["name"] == "omnicrawler_browser_decisions_total"]
    assert decisions == [{"name": "omnicrawler_browser_decisions_total", "labels": {
        "action": "upgrade" if enabled else "keep_http", "reason": "javascript_shell",
    }, "value": 1}]
    if enabled:
        assert result.meta["escalation_reason_code"] == "javascript_shell"
        assert result.meta["http_before_browser_bytes"] == len(body)
        assert snapshot["stage_durations"]["http_before_browser"]["average_seconds"] == 0.25
    else:
        assert "escalation_reason_code" not in result.meta
        assert "http_before_browser" not in snapshot["stage_durations"]


_DATA_ONLY = b'<script type="application/ld+json">{"name":"Catalog"}</script>' * 3
_EMPTY = b'<div id="app"><p class="empty">No entries</p></div>' + _DATA_ONLY


def _shell_route(tmp_path, state, *, body=_EMPTY, section=None, override=None, headers=None, explicit=False):
    """Only observe transport choice; the real Chromium case checks delivery."""
    from omnicrawler.extraction.extractors import HTMLProcessor
    from omnicrawler.fetching.browser_fetcher import BrowserFetcher
    from omnicrawler.fetching.http_client import HTTPFetcher
    from omnicrawler.sources.sources import GenericSource

    url = "https://example.invalid/"
    raw = {
        "source": {"kind": "static_html", "seeds": [url]},
        "extract": {"mode": "html", "item_selector": "article",
                    "processor_options": {"collection_contract": {"empty_selector": "p.empty"}}},
        "http": {"auto_browser_fallback": True},
        "browser": {"capture_api_responses": False},
    }
    if section:
        existing = raw.get(section)
        if not isinstance(existing, dict):
            existing = {}
            raw[section] = existing
        existing.update(override)
    pipeline = _PipelineFetch()
    pipeline.config = AppConfig(tmp_path / "task.yaml", tmp_path, raw, tmp_path)
    pipeline.source = GenericSource(pipeline.config)
    pipeline.registry = SimpleNamespace(processors={"html": HTMLProcessor}, fetchers={"browser": BrowserFetcher}, hooks={})
    pipeline._auth_provider = None
    pipeline._emit = lambda *_args, **_kwargs: []
    pipeline.scope = SimpleNamespace(allowed=lambda *_args: (True, ""))
    pipeline.robots = SimpleNamespace(allowed=lambda *_args: True)
    pipeline.metrics = RunMetrics()
    pipeline.state = state
    run_id = state.start_run("test", str(pipeline.config.path))
    calls = []

    def response(engine, request):
        calls.append(engine)
        return FetchResult(request, request.url, 200, {"content-type": "text/html; charset=utf-8", **(headers or {})},
                           body, 0.25)

    fetcher = HTTPFetcher(pipeline.config)
    fetcher.fetch = lambda request: response("http", request)
    browser = SimpleNamespace(fetch=lambda request: response("browser", request))
    pipeline._thread_fetcher = lambda name: fetcher if name == "http" else browser
    pipeline._fetch_checked(run_id, CrawlRequest(url, render=explicit))
    decisions = [row["labels"] for row in pipeline.metrics.snapshot()["counters"]
                 if row["name"] == "omnicrawler_browser_decisions_total"]
    return calls, decisions


def test_only_positive_inert_empty_avoids_shell_upgrade(tmp_path, state):
    assert _shell_route(tmp_path, state) == (["http"], [{"action": "keep_http", "reason": "confirmed_inert_empty"}])


@pytest.mark.parametrize("body", [
    _EMPTY.replace(b"No entries", b""),
    _EMPTY.replace(b' class="empty"', b""),
    _EMPTY.replace(b' class="empty"', b' class="empty" hidden'),
    _EMPTY + b"<article>Item</article>",
    _EMPTY + b"<script></script>",
    _EMPTY + b'<script type="module"></script>',
    _EMPTY + b'<script type="text/javascript" type="application/ld+json"></script>',
    _EMPTY + b'<script type="application/ld+json" src="/next"></script>',
    _EMPTY + b'<iframe src="/frame"></iframe>',
    _EMPTY + b'<meta http-equiv="refresh" content="0">',
    _EMPTY + b'<div onload="populate()"></div>',
    _EMPTY + b'<style>.empty {display:none}</style>',
    _EMPTY + b'<link rel="stylesheet" href="/style">',
    _EMPTY + b"<template>pending</template>",
    _EMPTY + b" " * 65536,
], ids=["no_text", "no_class", "hidden_class", "article", "script", "module_script",
        "dual_type_script", "external_jsonld", "iframe", "meta_refresh", "onload",
        "style", "stylesheet", "template", "trailing_spaces"])
def test_ambiguous_empty_keeps_original_upgrade(tmp_path, state, body):
    assert _shell_route(tmp_path, state, body=body)[0] == ["http", "browser"]


@pytest.mark.parametrize("section,override", [
    ("source", {"kind": "crawl"}), ("source", {"pagination": {"type": "link-header"}}),
    ("extract", {"processor_options": {}}), ("extract", {"embedded_json": {}}),
    ("extract", {"parser": "custom"}), ("extract", {"extractor": "custom"}),
    ("extract", {"processor_options": {"collection_contract": {"empty_selector": "["}}}),
    ("browser", {"capture_api_responses": True}), ("browser", {"readiness": {"selector": "article"}}),
    ("browser", {"actions": [{"action": "scroll_bottom"}]}), ("browser", {"persist_profile": True}),
    ("session", {"persist_cookies": True}), ("auth", {"provider": "custom"}),
    ("http", {"headers": {"X-Context": "test"}}), ("updates", {"enabled": True}),
    ("plugins", {"enabled_market_plugins": ["custom"]}),
])
def test_explicit_or_non_builtin_context_preserves_original_route(tmp_path, state, section, override):
    assert _shell_route(tmp_path, state, section=section, override=override)[0] == ["http", "browser"]


@pytest.mark.parametrize("header", ["refresh", "set-cookie", "content-range"])
def test_unverified_header_preserves_original_route(tmp_path, state, header):
    assert _shell_route(tmp_path, state, headers={header: "present"})[0] == ["http", "browser"]


def test_explicit_render_and_disabled_fallback_remain_authoritative(tmp_path, state):
    assert _shell_route(tmp_path, state, explicit=True) == (["browser"], [])
    assert _shell_route(tmp_path, state, section="http", override={"auto_browser_fallback": False}) == (
        ["http"], [{"action": "keep_http", "reason": "javascript_shell"}],
    )
