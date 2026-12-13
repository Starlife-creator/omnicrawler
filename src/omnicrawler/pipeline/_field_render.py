"""One-shot evidence on anonymous terminal pages. No record, event or edge writes here."""
from __future__ import annotations

from typing import Any

from ..core.collection_contract import render_fields
from ..core.config import AppConfig
from ..core.errors import ExtractionError, PermanentFetchError, TaskStoppedError
from ..core.models import CrawlRequest, FetchResult
from ..extraction.extractors import HTMLProcessor
from ..extraction.html_tools import (
    node_attr,
    node_text,
    parse_html_shared,
    select_nodes,
    shared_document_scope,
)
from ..fetching.browser_fetcher import BrowserFetcher
from ..fetching.browser_trial import FieldRenderRequest, TrialResources
from ..quality.quality import assess_record
from ..sources.sources import GenericSource

_Rows = dict[tuple[str, ...], dict[str, Any]]


@shared_document_scope()
def _inspect(config: AppConfig, result: FetchResult) -> tuple[_Rows, set[str]]:
    extract = config.section("extract")
    keys = config.section("updates")["identity_fields"]
    outcome = HTMLProcessor(config).process(result)
    if outcome.confirmed_empty:
        return {}, set()
    tree = parse_html_shared(result.body.decode("utf-8"))
    if not outcome.records or len(select_nodes(tree, extract["item_selector"])) != len(outcome.records):
        raise ExtractionError("缺少完整明细，无法证明补证前后的实体范围")
    rows: _Rows = {}
    missing: set[str] = set()
    for row in outcome.records:
        identity = tuple(row.data.get(k, "") for k in keys)
        if not all(isinstance(v, str) and v.strip() for v in identity) or identity in rows:
            raise ExtractionError("明细身份缺失或重复，无法安全补证")
        check = assess_record(row, extract["fields"])
        if check["validation_errors"] or any(isinstance(v, dict) and "error_type" in v for v in row.evidence.values()):
            raise ExtractionError("明细规则无法可靠执行，不能按缺字段补证")
        missing.update(check["missing_required"])
        rows[identity] = {k: v for k, v in row.data.items() if v not in ("", None)}
    if missing.intersection(config.section("http")["render_missing_fields"]) and not result.request.render and not any(
        node_attr(node, "src") is None and (node_attr(node, "type") or "").lower() in {
            "", "application/javascript", "text/javascript", "module",
        } and node_text(node).strip() for node in select_nodes(tree, "script")
    ):
        raise ExtractionError("必填字段缺失，未发现可由页面自身补齐的内联脚本")
    return rows, missing


def probe(stage: Any, result: FetchResult) -> _Rows | None:
    """The operator declares which fields can be completed by the page's own inline code."""
    cfg, request = stage.config, result.request
    if (cfg.trial or request.method != "GET" or request.body is not None or request.render
            or any(k.lower() not in {"if-none-match", "if-modified-since"} for k in request.headers)
            or result.status != 200 or result.final_url != request.url or request.kind != "page"
            or result.content_type != "text/html" or result.charset not in {"utf-8", "utf8"}
            or not 0 < len(result.body) <= 200_000 or "@" in request.url
            or any(k.lower() in {"refresh", "content-range", "set-cookie", "location"} for k in result.headers)
            or any(request.meta.get(k) for k in ("session", "account", "proxy"))
            or cfg.source_kind == "crawl" and request.depth < cfg.section("crawl").get("max_depth", 0)
            or type(stage.source) is not GenericSource or stage.registry.processors.get("html") is not HTMLProcessor
            or stage.registry.fetchers.get("browser") is not BrowserFetcher or stage.registry.hooks):
        return None
    body = result.body.lower()
    if any(marker in body for marker in (b"access denied", b"authentication required", b"captcha", b"too many requests")):
        return None
    selected = render_fields(cfg.raw)
    if not selected:
        return None
    rows, missing = _inspect(cfg, result)
    return rows if missing & selected else None


def render(stage: Any, request: CrawlRequest, original: FetchResult, rows: _Rows) -> FetchResult:
    """Never mix representations: a single, matching document must yield all complete rows."""
    def check_stop() -> None:
        if stage.run_control.read().get("stop_requested"):
            raise TaskStoppedError("已取消字段补证")

    check_stop()
    attempt = FieldRenderRequest(
        url=request.url, render=True, priority=request.priority, depth=request.depth, parent_url=request.parent_url,
        meta=dict(request.meta), expected_document=original.content_hash,
        resources=TrialResources(stage.config, stage.scope, stage.robots, stage.limiter, stage.egress),
    )
    try:
        result = stage._thread_fetcher("browser").fetch(attempt)
    except Exception as exc:
        check_stop()
        if isinstance(attempt.failure, PermissionError):
            raise attempt.failure from exc
        if isinstance(exc, PermissionError):
            raise
        raise PermanentFetchError("只读字段补证未完成，不重复请求") from exc
    check_stop()
    if (not attempt.attempted or attempt.failure or result.status != 200 or result.final_url != request.url
            or result.meta.get("navigation_timed_out")):
        raise ExtractionError("只读字段补证未返回完整的原页面")
    result.request = request
    current, missing = _inspect(stage.config, result)
    if missing or current.keys() != rows.keys() or any(
        current[key].get(k) != value for key, row in rows.items() for k, value in row.items()
    ):
        raise ExtractionError("补证后仍缺必填字段，或与先前实体、字段不一致")
    check_stop()
    return result
