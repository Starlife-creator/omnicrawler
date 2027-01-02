"""Route evidence table: versioned groups, paired comparison and pipeline switching."""
from __future__ import annotations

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


def _requests(count: int = 3, *, account: str = "a", render: bool = False) -> list[CrawlRequest]:
    return [CrawlRequest(f"https://example.test/page-{index}", render=render, meta={"account": account})
            for index in range(count)]


def _record_three(config: AppConfig, http_records, browser_records, **kwargs):
    result = None
    for request in _requests(3):
        result = record_paired_observation(
            config, request, http_records, browser_records, ttl_seconds=3_600, **kwargs,
        )
    assert result is not None
    return result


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


def test_paired_observation_requires_distinct_pages_and_revokes_on_conflict(tmp_path: Path) -> None:
    config = _config(tmp_path)
    request = _request()
    http_records = [{"record_type": "item", "data": {"id": 1}}]
    browser_records = [{"record_type": "item", "data": {"id": 1, "price": "10"}}]
    # One page cannot qualify by passing samples=3, even repeatedly.
    for _ in range(3):
        insufficient = record_paired_observation(
            config, request, http_records, browser_records, samples=3, now=1_000.0, ttl_seconds=600,
        )
        assert insufficient["decision"] is None and insufficient["reason"] == "insufficient_samples"
    assert insufficient["samples"] == 1 and insufficient["minimum_samples"] == 3
    assert route_decision_for_request(config, request, now=1_000.0) is None
    # Two distinct pages are still insufficient.
    second_page = _requests(1)[0]
    partial = record_paired_observation(config, second_page, http_records, browser_records,
                                        now=1_001.0, ttl_seconds=600)
    assert partial["decision"] is None and partial["reason"] == "insufficient_samples"
    assert partial["samples"] == 2
    # The third distinct page qualifies the group with real sample identities.
    third = record_paired_observation(config, _requests(3)[2], http_records, browser_records,
                                      now=1_002.0, ttl_seconds=600)
    assert third["decision"] == "browser_required" and third["evidence"]["samples"] == 3
    assert len(third["evidence"]["sample_keys"]) == 3
    assert route_decision_for_request(config, request, now=1_100.0) == "browser_required"
    conflict = record_paired_observation(
        config, _requests(4)[3], [{"record_type": "item", "data": {"id": 9}}], browser_records,
        now=1_100.0, ttl_seconds=600,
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
    result = _record_three(
        config,
        [{"record_type": "item", "data": {"id": 1}}],
        [{"record_type": "item", "data": {"id": 1, "price": "10"}}],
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
    assert _record_three(config, records, records)["decision"] == "http_equivalent"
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
    _record_three(config, records, records)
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


def test_pipeline_browser_actions_force_browser_without_evidence(tmp_path: Path) -> None:
    config = _config(tmp_path, actions=[{"action": "click", "selector": "#more"}])
    request = _request()
    pipeline, state, run_id, calls = _pipeline(
        tmp_path, config, http_body=b"<html><body>http</body></html>",
        browser_body=b"<html><body>browser</body></html>",
    )
    try:
        fetched = pipeline._fetch_checked(run_id, request)
        assert calls == ["browser"]
        assert fetched.meta["route_evidence"] == "interaction_requires_browser"
    finally:
        state.close()


def test_product_sampler_records_three_distinct_page_pairs(tmp_path: Path) -> None:
    from omnicrawler.core.models import FetchResult
    from omnicrawler.pipeline._route_sampling import sample_route_evidence

    config = _config(tmp_path)
    requests = _requests(3)
    fetched_urls: list[str] = []
    metrics = RunMetrics()

    def fetch(request):
        fetched_urls.append(request.url)
        return FetchResult(request, request.url, 200, {"content-type": "text/html; charset=utf-8"},
                           b"<html>record</html>", 0.01)

    class _Processor:
        def process(self, result):
            return SimpleNamespace(records=[{"record_type": "item", "data": {"id": 1}}])

    pipeline = SimpleNamespace(
        config=config, metrics=metrics,
        scope=SimpleNamespace(allowed=lambda *_args: (True, "")),
        robots=SimpleNamespace(allowed=lambda *_args: True),
        registry=SimpleNamespace(processors={"html": object()}),
        _processor=lambda _name: _Processor(),
        _transformers=[],
        source=SimpleNamespace(discover=lambda _result: []),
        _thread_fetcher=lambda _name: SimpleNamespace(fetch=fetch),
    )
    sample_route_evidence(pipeline, requests, "run-1")
    assert len(fetched_urls) == 6
    assert route_decision_for_request(config, requests[0]) == "http_equivalent"
    store = RouteEvidenceStore(tmp_path / "route_evidence.sqlite3")
    rows = store.rows()
    assert rows[0]["decision"] == "http_equivalent" and rows[0]["invalidated"] == ""
    samples = store.samples(rows[0]["group_key"])
    assert len(samples) == 3 and len({row["sample_key"] for row in samples}) == 3


def test_paired_group_mixed_page_decisions_conservatively_requires_browser(tmp_path: Path) -> None:
    config = _config(tmp_path)
    http_records = [{"record_type": "item", "data": {"id": 1}}]
    browser_records = [{"record_type": "item", "data": {"id": 1, "price": "10"}}]
    pages = _requests(4)
    for page in pages[:2]:
        record_paired_observation(config, page, http_records, browser_records, now=1_000.0, ttl_seconds=600)
    last = record_paired_observation(config, pages[2], http_records, http_records, now=1_000.0, ttl_seconds=600)
    assert last["samples"] == 3 and last["decision"] == "browser_required"
    assert set(last["evidence"]["page_decisions"].values()) == {"http_equivalent", "browser_required"}
    # Never reuse the HTTP-equivalent page to downgrade a mixed group.
    assert route_decision_for_request(config, pages[3], now=1_001.0) == "browser_required"


def test_paired_observation_keeps_hash_routes_as_distinct_pages(tmp_path: Path) -> None:
    config = _config(tmp_path)
    http_records = [{"record_type": "item", "data": {"id": 1}}]
    browser_records = [{"record_type": "item", "data": {"id": 1, "price": "10"}}]
    result = None
    for index in range(1, 4):
        result = record_paired_observation(
            config, CrawlRequest(f"https://example.test/app#/item/{index}"),
            http_records, browser_records, now=1_000.0, ttl_seconds=600,
        )
    assert result is not None and result["samples"] == 3 and result["decision"] == "browser_required"


def _sampler_pipeline(config, fetch, *, extra=None):
    from omnicrawler.pipeline._route_sampling import sample_route_evidence  # noqa: F401

    class _Processor:
        def process(self, result):
            return SimpleNamespace(records=[{"record_type": "item", "data": {"id": 1}}])

    values = dict(
        config=config, metrics=RunMetrics(),
        scope=SimpleNamespace(allowed=lambda *_args: (True, "")),
        robots=SimpleNamespace(allowed=lambda *_args: True),
        registry=SimpleNamespace(processors={"html": object()}),
        _processor=lambda _name: _Processor(),
        _transformers=[],
        source=SimpleNamespace(discover=lambda _result: []),
        _thread_fetcher=lambda _name: SimpleNamespace(fetch=fetch),
    )
    values.update(extra or {})
    return SimpleNamespace(**values)


def test_product_sampler_covers_distinct_url_shapes_and_page_key_work_is_linear(tmp_path: Path, monkeypatch) -> None:
    import omnicrawler.pipeline._route_sampling as sampling
    from omnicrawler.core.models import FetchResult
    from omnicrawler.pipeline._route_sampling import sample_route_evidence

    config = _config(tmp_path)
    requests = [CrawlRequest(f"https://example.test/detail/{i}") for i in range(1, 801)]
    requests.append(CrawlRequest("https://example.test/list"))
    fetched_urls: list[str] = []

    def fetch(request):
        fetched_urls.append(request.url)
        return FetchResult(request, request.url, 200, {"content-type": "text/html; charset=utf-8"},
                           b"<html>record</html>", 0.01)

    calls = {"n": 0}
    original = sampling._page_key

    def counting(request):
        calls["n"] += 1
        return original(request)

    monkeypatch.setattr(sampling, "_page_key", counting)
    sample_route_evidence(_sampler_pipeline(config, fetch), requests, "run-1")
    # The late /list shape is represented even though 800 detail pages come first.
    assert "https://example.test/list" in fetched_urls
    assert len([url for url in fetched_urls if "/detail/" in url]) == 4
    # 800 same-group requests used to trigger ~320400 page-key computations (O(n^2)).
    assert calls["n"] < 5 * len(requests)


def test_product_sampler_uses_auth_provider_and_robots_crawl_delay(tmp_path: Path) -> None:
    from omnicrawler.core.models import FetchResult
    from omnicrawler.pipeline._route_sampling import sample_route_evidence

    config = _config(tmp_path)
    seen: list[tuple[str, dict]] = []

    def fetch(request):
        seen.append((request.url, dict(request.headers or {})))
        return FetchResult(request, request.url, 200, {"content-type": "text/html; charset=utf-8"},
                           b"<html>record</html>", 0.01)

    def auth(request):
        return CrawlRequest(
            url=request.url, method=request.method, headers={**request.headers, "Authorization": "Bearer probe"},
            body=request.body, kind=request.kind, render=request.render, priority=request.priority,
            depth=request.depth, parent_url=request.parent_url, meta=dict(request.meta),
        )

    class _Limiter:
        def __init__(self):
            self.delays: list[tuple[str, float]] = []

        def set_host_delay(self, url: str, delay: float) -> None:
            self.delays.append((url, delay))

    limiter = _Limiter()
    pipeline = _sampler_pipeline(config, fetch, extra={
        "_auth_provider": auth, "limiter": limiter,
        "robots": SimpleNamespace(allowed=lambda *_args: True, crawl_delay_for=lambda _url: 2.0),
    })
    sample_route_evidence(pipeline, _requests(3), "run-1")
    # Both the HTTP and browser sampling arms carry the formal task's auth identity.
    assert len(seen) == 6 and all(headers.get("Authorization") == "Bearer probe" for _, headers in seen)
    # Same site restriction as formal fetch: robots Crawl-delay reaches the limiter.
    assert len(limiter.delays) == 6 and all(delay == 2.0 for _, delay in limiter.delays)


def test_product_sampler_reports_physical_egress_requests(tmp_path: Path) -> None:
    from omnicrawler.core.models import FetchResult
    from omnicrawler.pipeline._route_sampling import sample_route_evidence

    config = _config(tmp_path)
    state = {"requests": 0, "bytes": 0}

    def fetch(request):
        # One logical FetchResult but two physical requests/bytes (e.g. a retry).
        state["requests"] += 2
        state["bytes"] += 7
        return FetchResult(request, request.url, 200, {"content-type": "text/html; charset=utf-8"},
                           b"<html>record</html>", 0.01)

    pipeline = _sampler_pipeline(config, fetch, extra={
        "egress": SimpleNamespace(snapshot=lambda: SimpleNamespace(requests=state["requests"], response_bytes=state["bytes"])),
    })
    reports = sample_route_evidence(pipeline, _requests(3), "run-1")
    assert sum(report["physical_requests"] for report in reports) == 12
    assert sum(report["response_bytes"] for report in reports) == 42

