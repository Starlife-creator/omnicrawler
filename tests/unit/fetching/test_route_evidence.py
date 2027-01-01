"""Route evidence table: versioned groups, paired comparison and pipeline switching."""
from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace

from omnicrawler.core.config import AppConfig
from omnicrawler.core.models import CrawlRequest, FetchResult
from omnicrawler.fetching.route_evidence import (
    RouteEvidenceStore,
    compare_route_outputs,
    record_paired_observation,
    route_decision_for_request,
    route_group,
)
from omnicrawler.pipeline._fetch import _PipelineFetch
from omnicrawler.services.metrics import RunMetrics
from omnicrawler.state import StateStore


def _config(tmp_path: Path, *, actions=None, extract=None) -> AppConfig:
    raw = {
        "source": {"kind": "crawl", "seeds": ["https://example.test/page"]},
        "extract": extract or {"mode": "html", "fields": {"id": "id", "price": "price"}},
        "http": {"auto_browser_fallback": True},
        "browser": {"actions": actions or [], "engine": "playwright"},
    }
    return AppConfig(tmp_path / "task.yaml", tmp_path, raw, tmp_path)


def _request(account: str = "a", render: bool = False) -> CrawlRequest:
    return CrawlRequest("https://example.test/page", render=render, meta={"account": account})


def test_group_key_pins_template_fields_actions_and_compartment(tmp_path: Path) -> None:
    config = _config(tmp_path)
    base = route_group(config, _request("a"))["key"]
    assert base == route_group(config, _request("a"))["key"]
    assert base != route_group(config, _request("b"))["key"]
    changed_actions = _config(tmp_path, actions=[{"action": "click", "selector": "#next"}])
    assert base != route_group(changed_actions, _request("a"))["key"]
    changed_fields = _config(tmp_path, extract={"mode": "html", "fields": {"id": "id"}})
    assert base != route_group(changed_fields, _request("a"))["key"]


def test_store_records_expires_and_invalidates(tmp_path: Path) -> None:
    store = RouteEvidenceStore(tmp_path / "route_evidence.sqlite3")
    store.record("key", "http_equivalent", {"samples": 3}, 1_000.0, 2_000.0)
    assert store.lookup("key", now=1_500.0)["decision"] == "http_equivalent"
    assert store.lookup("key", now=2_001.0) is None
    store.invalidate("key", "drift")
    assert store.lookup("key", now=1_500.0) is None
    assert store.rows()[0]["invalidated"] == "drift"


def test_compare_recognizes_equal_and_more_complete_browser_outputs() -> None:
    http_records = [{"record_type": "item", "data": {"id": 1}}]
    browser_records = [{"record_type": "item", "data": {"id": 1, "price": "10"}}]
    assert compare_route_outputs(http_records, http_records)["decision"] == "http_equivalent"
    result = compare_route_outputs(http_records, browser_records)
    assert result["decision"] == "browser_required" and result["browser_superset"] is True
    conflict = compare_route_outputs(
        [{"record_type": "item", "data": {"id": 1}}],
        [{"record_type": "item", "data": {"id": 2}}],
    )
    assert conflict["decision"] is None
    # More fields on the HTTP side are not silently accepted; the group is left unknown.
    assert compare_route_outputs(browser_records, http_records)["decision"] is None


def test_paired_observation_requires_samples_and_revokes_on_conflict(tmp_path: Path) -> None:
    config = _config(tmp_path)
    request = _request()
    http_records = [{"record_type": "item", "data": {"id": 1}}]
    browser_records = [{"record_type": "item", "data": {"id": 1, "price": "10"}}]
    insufficient = record_paired_observation(
        config, request, http_records, browser_records, samples=2, now=1_000.0, ttl_seconds=600,
    )
    assert insufficient["decision"] is None and insufficient["reason"] == "insufficient_samples"
    assert route_decision_for_request(config, request, now=1_000.0) is None
    recorded = record_paired_observation(
        config, request, http_records, browser_records, samples=3, now=1_000.0, ttl_seconds=600,
    )
    assert recorded["decision"] == "browser_required"
    assert route_decision_for_request(config, request, now=1_100.0) == "browser_required"
    conflict = record_paired_observation(
        config, request, [{"record_type": "item", "data": {"id": 9}}], browser_records,
        samples=3, now=1_100.0, ttl_seconds=600,
    )
    assert conflict["decision"] is None and conflict["reason"] == "paired_output_mismatch"
    assert route_decision_for_request(config, request, now=1_100.0) is None


def _pipeline(tmp_path: Path, config: AppConfig, *, http_body: bytes, browser_body: bytes):
    state = StateStore(tmp_path / "state.sqlite")
    pipeline = _PipelineFetch()
    pipeline.config = config
    pipeline._auth_provider = None
    pipeline._emit = lambda *_args, **_kwargs: []
    pipeline.scope = SimpleNamespace(allowed=lambda *_args: (True, ""))
    pipeline.robots = SimpleNamespace(allowed=lambda *_args: True)
    pipeline.metrics = RunMetrics()
    pipeline.state = state
    run_id = state.start_run("test", str(config.path))
    calls: list[str] = []

    def fetch(engine: str, request: CrawlRequest) -> FetchResult:
        calls.append(engine)
        body = http_body if engine == "http" else browser_body
        return FetchResult(request, request.url, 200, {"content-type": "text/html; charset=utf-8"}, body, 0.1)

    pipeline._thread_fetcher = lambda name: SimpleNamespace(
        fetch=lambda request, engine=name: fetch(engine, request)
    )
    return pipeline, state, run_id, calls


def test_pipeline_browser_required_group_skips_http(tmp_path: Path) -> None:
    config = _config(tmp_path)
    request = _request()
    result = record_paired_observation(
        config, request,
        [{"record_type": "item", "data": {"id": 1}}],
        [{"record_type": "item", "data": {"id": 1, "price": "10"}}],
        samples=3, now=time.time(), ttl_seconds=3_600,
    )
    assert result["decision"] == "browser_required"
    pipeline, state, run_id, calls = _pipeline(
        tmp_path, config,
        http_body=b"<html><body>http</body></html>",
        browser_body=b"<html><body>browser</body></html>",
    )
    try:
        fetched = pipeline._fetch_checked(run_id, request)
        assert calls == ["browser"]
        assert fetched.meta["route_evidence"] == "browser_required"
    finally:
        state.close()


def test_pipeline_http_equivalent_group_downgrades_browser_request(tmp_path: Path) -> None:
    config = _config(tmp_path)
    request = _request(render=True)
    records = [{"record_type": "item", "data": {"id": 1}}]
    assert record_paired_observation(
        config, request, records, records, samples=3, now=time.time(), ttl_seconds=3_600,
    )["decision"] == "http_equivalent"
    pipeline, state, run_id, calls = _pipeline(
        tmp_path, config,
        http_body=b"<html><body>same</body></html>",
        browser_body=b"<html><body>same</body></html>",
    )
    try:
        fetched = pipeline._fetch_checked(run_id, request)
        assert calls == ["http"]
        assert fetched.meta["route_evidence"] == "http_equivalent"
    finally:
        state.close()


def test_pipeline_http_evidence_revoked_when_browser_decision_needed(tmp_path: Path) -> None:
    config = _config(tmp_path)
    request = _request(render=True)
    records = [{"record_type": "item", "data": {"id": 1}}]
    record_paired_observation(config, request, records, records, samples=3,
                              now=time.time(), ttl_seconds=3_600)
    shell = b'<div id="root"></div><script></script><script></script><script></script>'
    pipeline, state, run_id, calls = _pipeline(
        tmp_path, config, http_body=shell,
        browser_body=b"<html><body>rendered record</body></html>",
    )
    try:
        pipeline._fetch_checked(run_id, request)
        assert calls == ["http", "browser"]
        assert route_decision_for_request(config, request) is None
    finally:
        state.close()


def test_compare_recognizes_browser_only_discovery() -> None:
    records = [{"record_type": "item", "data": {"id": 1}}]
    same = compare_route_outputs(records, records)
    assert same["decision"] == "http_equivalent"
    more_links = compare_route_outputs(
        records, records, http_discovery=[], browser_discovery=["https://example.test/page/2"],
    )
    assert more_links["decision"] == "browser_required"
    assert more_links["browser_discovery_superset"] is True
    # Losing a discovered request on the browser side is not accepted as equivalent.
    fewer_links = compare_route_outputs(
        records, records, http_discovery=["https://example.test/page/2"], browser_discovery=[],
    )
    assert fewer_links["decision"] is None
