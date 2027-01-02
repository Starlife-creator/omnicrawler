"""Product-driven paired route sampling used before a formal crawl starts."""
from __future__ import annotations

import logging
import re
import time
from collections import OrderedDict
from typing import Any
from urllib.parse import urlsplit

from ..core.models import CrawlRequest
from ..extraction import extractors
from ..fetching.route_evidence import (
    DEFAULT_TTL_SECONDS,
    MINIMUM_SAMPLES,
    record_paired_observation,
    route_decision_for_request,
    route_group,
)
from ..plugins.plugin_runtime import transform_record

LOGGER = logging.getLogger("omnicrawler")


def _page_key(request: CrawlRequest) -> str:
    # Keep the fragment: hash-routed pages with different fragments are distinct
    # pages even though their HTTP request path is the same.
    return request.url


def _shape_key(request: CrawlRequest) -> str:
    """URL path shape used only to pick representative samples within a group."""
    base = request.url.split("#", 1)[0].split("?", 1)[0]
    path = urlsplit(base).path
    parts = [re.sub(r"[0-9a-fA-F]{8,}", "{id}", re.sub(r"\d+", "{n}", part)) for part in path.split("/") if part]
    return "/" + "/".join(parts) + ("#" if "#" in request.url else "")


def _select_samples(bucket: list[CrawlRequest]) -> list[CrawlRequest]:
    """Up to three distinct pages; cover different URL shapes first."""
    selected: list[CrawlRequest] = []
    pages: set[str] = set()
    shapes: set[str] = set()
    for request in bucket:
        page, shape = _page_key(request), _shape_key(request)
        if page in pages or shape in shapes:
            continue
        selected.append(request)
        pages.add(page)
        shapes.add(shape)
        if len(selected) >= MINIMUM_SAMPLES:
            return selected
    for request in bucket:
        page = _page_key(request)
        if page in pages:
            continue
        selected.append(request)
        pages.add(page)
        if len(selected) >= MINIMUM_SAMPLES:
            break
    return selected


def _observe(pipeline: Any, request: CrawlRequest, *, render: bool) -> tuple[list[Any] | None, list[str]]:
    auth = getattr(pipeline, "_auth_provider", None)
    if auth is not None:
        from ..plugins.plugin_runtime import prepare_request
        request = prepare_request(auth, request)
    root_url = request.meta.get("root_url")
    allowed, reason = pipeline.scope.allowed(request.url, str(root_url) if root_url else None)
    if not allowed:
        raise PermissionError(reason)
    if not pipeline.robots.allowed(request.url):
        raise PermissionError("robots.txt不允许采样此地址")
    limiter = getattr(pipeline, "limiter", None)
    crawl_delay = getattr(pipeline.robots, "crawl_delay_for", None)
    if limiter is not None and callable(crawl_delay):
        declared = crawl_delay(request.url)
        if declared is not None:
            limiter.set_host_delay(request.url, declared)
    if render:
        engine_name = "browser"
    else:
        http_engine = str(pipeline.config.section("http").get("engine", "urllib")).lower()
        engine_name = "httpx_async" if http_engine == "httpx_async" else "http"
    sample_request = CrawlRequest(
        url=request.url, method=request.method, headers=dict(request.headers or {}), body=request.body,
        kind=request.kind, render=render, priority=request.priority, depth=request.depth,
        parent_url=request.parent_url, meta={**request.meta, "_route_sampling": True},
    )
    fetcher = pipeline._thread_fetcher(engine_name)
    result = fetcher.fetch(sample_request)
    pipeline.metrics.record_fetch(result, engine=engine_name, escalated=False)
    if result.status in (204, 205, 206) or not 200 <= int(result.status) < 300:
        raise RuntimeError(f"route sample received HTTP {result.status}")
    try:
        processor_name = extractors.choose_processor(result)
        if processor_name not in pipeline.registry.processors:
            raise RuntimeError(f"route sample has no loaded processor: {processor_name}")
        processor = pipeline._processor(processor_name)
        outcome = processor.process(result)
        converted: list[Any] = list(outcome.records)
        for transformer in pipeline._transformers:
            converted = [transform_record(transformer, record) for record in converted]
        records: list[Any] | None = converted
    except Exception as exc:  # noqa: BLE001 - one arm's extraction failure is not the other arm's result
        LOGGER.info("路线采样本臂抽取不可用，保留另一臂比较: %s", exc)
        records = None
    discovery = pipeline.source.discover(result)
    links = [child.url for child in discovery if child is not None and getattr(child, "url", None)]
    return records, links


def _metric_totals(snapshot: dict[str, Any]) -> tuple[int, int]:
    requests = 0
    response_bytes = 0
    for row in snapshot.get("counters", []):
        name = str(row.get("name", ""))
        value = int(float(row.get("value", 0) or 0))
        if name == "omnicrawler_requests_total":
            requests += value
        elif name == "omnicrawler_response_bytes_total":
            response_bytes += value
    return requests, response_bytes

def _phase_totals(pipeline: Any) -> tuple[int, int]:
    """Physical requests/bytes for one sampling phase, not logical FetchResults.

    EgressBroker counts each retry, redirect hop and browser subrequest.  Fall
    back to the logical metrics only when a bare pipeline has no egress counter.
    """
    egress = getattr(pipeline, "egress", None)
    snapshot = getattr(egress, "snapshot", None)
    if callable(snapshot):
        try:
            current = snapshot()
            return int(current.requests), int(current.response_bytes)
        except Exception:  # noqa: BLE001 - optional accounting must not stop sampling
            pass
    return _metric_totals(pipeline.metrics.snapshot())

def sample_route_evidence(pipeline: Any, requests: list[CrawlRequest], run_id: str) -> list[dict[str, Any]]:
    """Sample eligible groups with real HTTP/browser pairs without writing outputs.

    Only groups with at least three distinct GET pages are sampled.  Every page
    is counted separately by ``record_paired_observation``; one seed repeated or
    a caller-supplied sample count cannot qualify.  Sampling keeps one formal
    output path untouched: it only returns comparison records and records route
    evidence before the actual crawl decides its transport.
    """
    config = pipeline.config
    if config.section("browser").get("actions"):
        return []
    groups: OrderedDict[str, list[CrawlRequest]] = OrderedDict()
    seen_pages: dict[str, set[str]] = {}
    for request in requests:
        if request.method.upper() != "GET" or request.body is not None:
            continue
        key = route_group(config, request)["key"]
        bucket = groups.setdefault(key, [])
        pages = seen_pages.setdefault(key, set())
        page = _page_key(request)
        if page not in pages:
            pages.add(page)
            bucket.append(request)
    summaries: list[dict[str, Any]] = []
    for key, bucket in groups.items():
        if len(bucket) < MINIMUM_SAMPLES:
            continue
        if route_decision_for_request(config, bucket[0]) is not None:
            continue
        selected = _select_samples(bucket)
        outcome_rows: list[dict[str, Any]] = []
        started = time.perf_counter()
        before_requests, before_bytes = _phase_totals(pipeline)
        try:
            for request in selected:
                http_records, http_links = _observe(pipeline, request, render=False)
                browser_records, browser_links = _observe(pipeline, request, render=True)
                if browser_records is None:
                    # The browser arm could not produce evidence; keep the default route.
                    continue
                if http_records is None:
                    if not (browser_records or browser_links):
                        continue
                    # HTTP cannot even extract this page while the rendered arm can:
                    # compare it as a browser-required page instead of aborting the group.
                    http_records = []
                outcome = record_paired_observation(
                    config, request, http_records, browser_records,
                    http_discovery=http_links, browser_discovery=browser_links,
                    ttl_seconds=DEFAULT_TTL_SECONDS, now=time.time(),
                    details={"sampled_by": "pipeline", "run_id": run_id, "page": _page_key(request)},
                )
                outcome_rows.append({"url": _page_key(request), "decision": outcome.get("decision"),
                                     "reason": outcome.get("reason"), "samples": outcome.get("samples")})
        except Exception as exc:  # sampling is optional; preserve the default route
            LOGGER.warning("路线配对采样未完成，保留默认路径: %s", exc)
            elapsed_ms = round((time.perf_counter() - started) * 1000.0, 3)
            after_requests, after_bytes = _phase_totals(pipeline)
            summaries.append({"group_key": key, "error": f"{type(exc).__name__}: {exc}",
                              "samples": outcome_rows, "elapsed_ms": elapsed_ms,
                              "physical_requests": after_requests - before_requests,
                              "response_bytes": after_bytes - before_bytes})
            continue
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 3)
        after_requests, after_bytes = _phase_totals(pipeline)
        summaries.append({"group_key": key, "samples": outcome_rows,
                          "decision": outcome_rows[-1].get("decision") if outcome_rows else None,
                          "urls": [_page_key(item) for item in selected],
                          "elapsed_ms": elapsed_ms,
                          "physical_requests": after_requests - before_requests,
                          "response_bytes": after_bytes - before_bytes})
    pipeline.route_sampling_report = summaries
    return summaries
