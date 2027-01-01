"""Product-driven paired route sampling used before a formal crawl starts."""
from __future__ import annotations

import logging
import time
from collections import OrderedDict
from typing import Any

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
    return request.url.split("#", 1)[0]


def _observe(pipeline: Any, request: CrawlRequest, *, render: bool) -> tuple[list[Any], list[str]]:
    root_url = request.meta.get("root_url")
    allowed, reason = pipeline.scope.allowed(request.url, str(root_url) if root_url else None)
    if not allowed:
        raise PermissionError(reason)
    if not pipeline.robots.allowed(request.url):
        raise PermissionError("robots.txt不允许采样此地址")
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
    processor_name = extractors.choose_processor(result)
    if processor_name not in pipeline.registry.processors:
        raise RuntimeError(f"route sample has no loaded processor: {processor_name}")
    processor = pipeline._processor(processor_name)
    outcome = processor.process(result)
    records = list(outcome.records)
    for transformer in pipeline._transformers:
        records = [transform_record(transformer, record) for record in records]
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
    for request in requests:
        if request.method.upper() != "GET" or request.body is not None:
            continue
        key = route_group(config, request)["key"]
        bucket = groups.setdefault(key, [])
        if _page_key(request) not in {_page_key(item) for item in bucket}:
            bucket.append(request)
    summaries: list[dict[str, Any]] = []
    for key, bucket in groups.items():
        if len(bucket) < MINIMUM_SAMPLES:
            continue
        if route_decision_for_request(config, bucket[0]) is not None:
            continue
        selected = bucket[:MINIMUM_SAMPLES]
        outcome_rows: list[dict[str, Any]] = []
        started = time.perf_counter()
        before_requests, before_bytes = _metric_totals(pipeline.metrics.snapshot())
        try:
            for request in selected:
                http_records, http_links = _observe(pipeline, request, render=False)
                browser_records, browser_links = _observe(pipeline, request, render=True)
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
            after_requests, after_bytes = _metric_totals(pipeline.metrics.snapshot())
            summaries.append({"group_key": key, "error": f"{type(exc).__name__}: {exc}",
                              "samples": outcome_rows, "elapsed_ms": elapsed_ms,
                              "physical_requests": after_requests - before_requests,
                              "response_bytes": after_bytes - before_bytes})
            continue
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 3)
        after_requests, after_bytes = _metric_totals(pipeline.metrics.snapshot())
        summaries.append({"group_key": key, "samples": outcome_rows,
                          "decision": outcome_rows[-1].get("decision") if outcome_rows else None,
                          "urls": [_page_key(item) for item in selected],
                          "elapsed_ms": elapsed_ms,
                          "physical_requests": after_requests - before_requests,
                          "response_bytes": after_bytes - before_bytes})
    pipeline.route_sampling_report = summaries
    return summaries

