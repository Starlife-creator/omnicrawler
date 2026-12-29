"""Extract mixin: result handling (extract/discover/archive) and quality staging."""

from __future__ import annotations

import hashlib
import json
import logging
import mimetypes
import re
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..core.builtin_alias import AliasRejectedError, BuiltinAlias
from ..core.errors import CollectionContractMismatchError, ExtractionError
from ..core.models import CrawlRequest, ExtractedRecord, FetchResult, ProcessResult
from ..core.plugin_record_batch import IDENTITY_FIELD, batch_selection
from ..extraction import extractors
from ..extraction.api_discovery import write_discovery_bundle
from ..extraction.html_tools import shared_document_scope
from ..extraction.topic_filter import evaluate_topic, filter_records, matches_focus_keyword
from ..plugins.plugin_runtime import transform_record
from ..quality.data_intelligence import enrich_records
from ..quality.quality import assess_records
from ..state.page_commit import PageCommit
from ._mixin_base import _PipelineBase
from .record_ingress import accept_main_records
from .response_occurrence import LocalOccurrence
from .response_occurrence import enabled as occurrence_enabled

LOGGER = logging.getLogger("omnicrawler")

# B-2 闸门：模板渲染后可能残留的未填充占位符（如 {{list_selector}}）
_PLACEHOLDER_RE = re.compile(r"\{\{.*?\}\}")


def _strip_placeholders(value: Any) -> Any:
    """递归清空模板渲染后残留的 {{...}} 占位符，避免字面文本泄漏进选择器。

    占位符清空后把连续空白折叠为单个空格，避免选择器中出现无效的双空格分隔。
    """
    if isinstance(value, dict):
        return {key: _strip_placeholders(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_strip_placeholders(item) for item in value]
    if isinstance(value, str):
        cleaned = _PLACEHOLDER_RE.sub("", value).strip()
        return re.sub(r"\s+", " ", cleaned)
    return value


def _accepted_detail(
    result: FetchResult, records: list[ExtractedRecord], fields: Any, keys: tuple[str, ...], seen: set[bytes],
) -> bool:
    """Only one contract-checked row with a real required business key, never raw input volume."""
    from ..quality.output_metrics import record_quality_counts

    if not keys or not isinstance(fields, dict):
        return False
    for key in keys:
        rule = fields.get(key)
        if (not isinstance(rule, dict) or rule.get("required") is not True or "default" in rule
                or not isinstance(rule.get("selector"), str) or not rule["selector"].strip()
                or rule.get("source") or "jsonld_path" in rule):
            return False
    # Storage identity includes the payload. A price revision is not a new
    # entity. Remember only digests for this run, including multi-row lists.
    fresh = False
    for record in records:
        if len(seen) >= 4096:
            return False
        values = [record.data.get(key) for key in keys]
        if not all(isinstance(v, str) and v.strip() for v in values):
            continue
        digest = hashlib.sha256(json.dumps([str(v).strip() for v in values]).encode()).digest()
        fresh = digest not in seen
        seen.add(digest)
    return (len(records) == 1 and fresh and result.status == 200
            and result.request.url == result.final_url and not result.request.render and result.request.kind == "page"
            and result.request.method == "GET" and not result.request.body and not result.request.headers
            and record_quality_counts([records[0].evidence])["valid"] == 1)


def _strict_focus_link(result: FetchResult, child: CrawlRequest, keywords: object) -> bool:
    """Keep the existing inherited gate for an explicitly generated Link continuation only."""
    if child.meta.get("_api_pagination_generated") is True:
        receipt = result.meta.get("pagination_diagnostic")
        return (isinstance(receipt, dict) and receipt.get("pagination_kind") == "link-header"
                and receipt.get("stop_reason") == "next_request_generated" and child.parent_url == result.final_url
                and child.priority == result.request.priority > 0)
    # An HTML rel=next or selector annotation is a scheduling hint, not evidence.
    return matches_focus_keyword(child.url, child.meta.get("anchor"), keywords)


def _detail_peer(parent: str, child: CrawlRequest, paths: list[str]) -> bool:
    """Literal sibling in the same declared directory; never a pagination task."""
    if (child.kind != "page" or child.render or child.method != "GET" or child.body or child.headers
            or child.meta.get("_priority_next") or child.meta.get("_api_pagination_generated")):
        return False
    before, after = urlsplit(parent), urlsplit(child.url)
    return (not before.path.endswith("/") and not after.path.endswith("/")
            and before.scheme == after.scheme and before.netloc == after.netloc
            and before.path.rpartition("/")[0] == after.path.rpartition("/")[0]
            and before.path.rpartition("/")[0] in {prefix.rstrip("/") for prefix in paths})


def _enqueue_processor_requests(
    stage: Any, run_id: str, result: FetchResult, requests: Any, summary: dict[str, Any], *,
    page: PageCommit | None = None,
) -> None:
    """把 **processor / parser / extractor 返回的派生请求**入队。

    ## 为什么此前是缺陷

    `docs/PLUGIN_CONTRACT.md` 规定 `processor.process` 返回
    `{"records": [...], "requests": [...], "artifact_path": null}`，适配器
    （`plugins/plugin_subprocess_adapter.py`）也老实解析了 `requests` ——
    但**管道从来没有读过它**。于是「解析这一页，再按结果去抓详情页」这条能力
    只存在于契约文档里；实际行为是派生请求被静默丢弃，采集在第一层就结束。
    用户按文档写插件，跑出来结果不对却查不到原因。

    ## 判据（与 HTML 链接发现一致，不另立一套）

    * 统一走 `stage.scope.allowed()`：作用域、`same_host`、域名白名单由既有策略裁决；
    * 受 `crawl.max_depth` 约束（入队后仍受 max_pages 与既有 frontier 限流）；
    * 去重交给 `state.enqueue()`；重复计数不算错误；
    * 每条都写进 discover 步骤的 summary 与边表，用户能查到「这个请求是谁给的」；
    * **不静默吞异常**：返回结构不对说明插件违反契约，应判错而不是当环境问题跳过。
    """
    if not requests:
        return
    try:
        children = list(requests)
    except TypeError as exc:
        raise ExtractionError(
            f"processor 返回的 requests 不是可迭代对象: {type(requests).__name__}"
        ) from exc
    # ★ 先**整批校验**再入队：逐个校验会让「第 3 条不合规」时前 2 条已经进 frontier，
    #   于是同一份坏输出在不同运行下留下不同的部分结果 —— 排查时最难对齐的那种。
    #   契约违反是**整批**无效，不是"前面几条还算数"。
    for child in children:
        if not isinstance(child, CrawlRequest):
            raise ExtractionError(
                f"processor 返回的 requests 含非 CrawlRequest 项: {type(child).__name__}"
            )
    queue = page or stage.state
    root = result.request.meta.get("root_url") or result.final_url
    summary.setdefault("discovered", 0)
    summary.setdefault("enqueued", 0)
    summary.setdefault("rejected", 0)
    summary.setdefault("duplicates", 0)
    edges: list[dict[str, Any]] = []
    depth_limited = result.request.depth >= int(stage.config.section("crawl").get("max_depth", 3))
    for child in children:
        summary["discovered"] += 1
        allowed, reason = stage.scope.allowed(child.url, str(root))
        if not allowed:
            decision = "scope_rejected"
        elif depth_limited:
            decision, reason = "depth_limit", "crawl.max_depth"
        elif queue.enqueue(child):
            decision, reason = "enqueued", ""
        else:
            decision, reason = "duplicate", "already in frontier"
        summary[{"enqueued": "enqueued", "duplicate": "duplicates"}.get(decision, "rejected")] += 1
        edges.append({
            "fingerprint": child.fingerprint, "url": child.url, "kind": child.kind,
            "depth": child.depth, "decision": decision,
            "reason": reason or "processor.requests",
            "parent_fingerprint": result.request.fingerprint, "parent_url": result.final_url,
        })
    if run_id and edges:
        queue.save_discovery_edges(run_id, result.request.fingerprint, edges)

class _PipelineExtract(_PipelineBase):
    @shared_document_scope()
    def _handle_result(
        self,
        run_id: str,
        result: FetchResult,
        maximum_depth: int,
        *,
        feedback: dict[str, str] | None = None,
        seen_keys: set[bytes] | None = None,
        page: PageCommit | None = None,
        persist_response: bool = True,
        discover: bool = True,
        write_records: Callable[..., None] | None = None,
    ) -> None:
        if "paper_metadata" in self.config.section("extract"):
            from ..core.paper_metadata import check_response

            check_response(result, self.config.section("source").get("seeds", []))
        if any(isinstance(transformer, BuiltinAlias) for transformer in self._transformers):
            if (result.status != 200 or result.request.kind == "asset"
                    or result.content_type != "text/html" or result.meta.get("local_import") is not True):
                raise AliasRejectedError("builtin.copy_missing_alias requires a successful local HTML response")
        raw_path: Path | None = None
        archive = (
            persist_response
            and result.status != 304
            and bool(self.config.section("incremental").get("archive_raw", True))
        )
        if archive and result.request.kind != "asset":
            suffix = mimetypes.guess_extension(result.content_type) or ".bin"
            stored = self.object_store.put(
                f"raw/{result.request.fingerprint}_{result.content_hash[:12]}{suffix}",
                result.body,
                content_type=result.content_type,
            )
            raw_path = stored.local_path
        api_responses = result.meta.get("api_responses", []) if persist_response else []
        if api_responses:
            api_archive = self.object_store.put(
                f"raw/browser_api/{result.request.fingerprint}_{result.content_hash[:12]}.json",
                json.dumps(api_responses, ensure_ascii=False, indent=2, default=str).encode("utf-8"),
                content_type="application/json",
            )
            result.meta["api_archive_path"] = (
                str(api_archive.local_path) if api_archive.local_path else api_archive.uri
            )
            if self.config.section("browser").get("auto_generate_api_templates", True):
                discovery = write_discovery_bundle(
                    api_responses,
                    self.workspace / "output" / "api_discovery",
                    name=result.request.fingerprint[:16],
                )
                result.meta["api_discovery"] = discovery
                self._api_discoveries.append(discovery)
        # ★ 2026-11-29：``updates.detect_same_url_changes`` / ``updates.keep_versions``
        #   此前**零读取点** —— save_response 无条件比对同 URL 上一条、无条件记账，
        #   于是把这两个键设成 false 不会有任何效果。
        #
        # ★ 配置只在**真的要落盘**时才读：``persist_response=False`` 的路径
        #   （以及只做质量评估的轻量调用方）没有 ``self.config``，
        #   无条件读配置会 AttributeError —— 测试当场抓到过一次。
        occurrence_id = None
        changed = True
        if (persist_response and result.status == 200 and result.meta.get("local_import") is True
                and not result.meta.get("not_modified") and occurrence_enabled(self.config)):
            from ..services.storage_backends import LocalObjectStore
            from ..sources.sources import GenericSource

            if type(self.source) is GenericSource and type(self.object_store) is LocalObjectStore:
                _updates = self.config.section("updates")
                changed, occurrence_id = self.state.save_response_occurrence(
                    run_id, result, str(raw_path) if raw_path else None,
                    detect_same_url_changes=bool(_updates.get("detect_same_url_changes", True)),
                    keep_versions=bool(_updates.get("keep_versions", True)),
                )
        if occurrence_id is None and persist_response:
            _updates = self.config.section("updates")
            changed = self.state.save_response(
                run_id, result, str(raw_path) if raw_path else None,
                detect_same_url_changes=bool(_updates.get("detect_same_url_changes", True)),
                keep_versions=bool(_updates.get("keep_versions", True)),
            )

        if result.status == 304:
            # A 304 only validates bytes, not extraction rules or quality settings.
            if self._reuse_notification_observation(run_id, result):
                return
            headers = {key: value for key, value in result.request.headers.items()
                       if key.casefold() not in {"if-none-match", "if-modified-since"}}
            request = replace(result.request, headers=headers, meta={**result.request.meta,
                              "_fingerprint_override": result.request.fingerprint,
                              "_require_extraction_body": True})
            refreshed = self._fetch_checked(run_id, request)
            if refreshed.status == 304:
                raise ExtractionError("提取依赖已变化，但重新请求仍未返回正文，不能复用旧字段")
            self._handle_result(
                run_id, refreshed, maximum_depth, persist_response=persist_response,
                discover=discover, write_records=write_records, page=page,
            )
            for _learning_key in ("_accepted_new_records", "_accepted_new_entities"):
                if _learning_key in refreshed.meta:
                    result.meta[_learning_key] = refreshed.meta[_learning_key]
            return

        # S4.5 P3#136：choose_processor 只调一次（binary 判定与提取选择共用）
        processor_name = extractors.choose_processor(result)
        eligible = False
        is_binary = processor_name == "binary"
        if "plugin_batch" in self.config.section("extract") and (result.request.kind == "asset" or is_binary):
            raise ExtractionError("E_CONTRACT: record_batch pilot needs a non-binary file input")
        if result.request.kind == "asset" or is_binary:
            topic_config = self.config.section("selection").get("topic", {})
            if isinstance(topic_config, dict) and topic_config.get("enabled", False):
                candidate = {
                    "url": result.final_url,
                    "anchor": result.request.meta.get("anchor", ""),
                    "title": result.request.meta.get("title", ""),
                }
                decision = evaluate_topic(candidate, topic_config)
                keep_candidate = bool(topic_config.get("keep_uncertain", True)) and not decision.excluded
                if not decision.matched and not keep_candidate:
                    LOGGER.info("附件因主题规则被跳过: %s (%s)", result.final_url, decision.reason)
                    return
            path = self._save_artifact(result)
            self.state.save_artifact(run_id, result, path)
            self.state.save_record_observation(run_id, result, [])
            return

        if (not changed and self.config.section("incremental").get("skip_unchanged", True)
                and not any(isinstance(transformer, BuiltinAlias) for transformer in self._transformers)):
            # 未变化只表示无需重复提取，不表示无需重建发现链。游标 API 的派生
            # 请求会在新周期清理；若在这里提前返回，种子未变化时后续页永远不再
            # 访问。普通 HTML 发现到的既有 URL 仍由 frontier 指纹去重。
            if self._reuse_notification_observation(run_id, result):
                self._discover_checked(run_id, result, maximum_depth, page=page, discover=discover)
                return
            # Older databases or changed extraction scopes need one fresh extraction.

        # === Stage: Extract ===
        # B-2 闸门：逐 URL 模板强制覆盖（source.seed_template_overrides）。
        # 命中时仅本条文档使用覆盖后的提取配置（临时 AppConfig，不改共享 self.config，线程安全）。
        per_url_extract, per_url_config = self._per_url_extract_override(result)
        extract_sec = per_url_extract if per_url_extract is not None else self.config.section("extract")
        mode = str(extract_sec.get("mode", "auto")).lower()
        # S4.5 P3#136：复用上方 binary 判定的 processor_name（auto 模式）
        if mode != "auto":
            processor_name = mode
        parser_name = str(extract_sec.get("parser", "")).strip().casefold()
        extractor_name = str(extract_sec.get("extractor", "")).strip().casefold()
        selection = batch_selection(extract_sec)
        task_selection = batch_selection(self.config.section("extract"))
        if selection != task_selection or (selection is not None and per_url_extract is not None):
            raise ExtractionError("E_CONTRACT: record_batch requires the explicit task selection, not a URL override")
        if selection is not None:
            from ..sources.local_files import seed as local_seeds

            if (self.config.source_kind != "file" or result.meta.get("local_import") is not True
                    or result.final_url != result.request.url
                    or not any(req.url == result.final_url for req in local_seeds(self.config))):
                raise ExtractionError("E_CONTRACT: record_batch accepts only explicitly selected local files")
        if parser_name and extractor_name:
            raise ValueError("extract.parser and extract.extractor cannot both be selected")
        if mode != "auto" and not (parser_name or extractor_name or processor_name in self.registry.processors):
            raise ExtractionError(f"未加载 extract.mode 指定的处理器 {mode!r}。请检查插件是否安装并在此任务启用。")
        plugin_processor = False
        if parser_name or extractor_name or processor_name in self.registry.processors:
            try:
                # S2.5.33：提取阶段整体隔离——异常以 ExtractionError 上抛，
                # 上游记为 stage="extract" 而非 "fetch"
                processor = (
                    self._processor(parser_name, parser=True, config=per_url_config)
                    if parser_name
                    else self._processor(extractor_name, extractor=True, config=per_url_config)
                    if extractor_name
                    else self._processor(processor_name, config=per_url_config)
                )
                from ..plugins.plugin_subprocess_adapter import SubprocessProcessorAdapter
                plugin_processor = isinstance(processor, SubprocessProcessorAdapter)
                with self.state.observed_step(run_id, "extract", result.request.fingerprint,
                                              parent_id="fetch:" + result.request.fingerprint) as summary:
                    batch = None
                    if selection is None:
                        if persist_response and type(processor) is extractors.JSONProcessor and not (parser_name or extractor_name):
                            summary["input_content_sha256"] = result.content_hash
                            # An input observation and an archived input are independent;
                            # even a local archive that was written may be unavailable later.
                            summary["input_material"] = ("local_archive_written" if raw_path is not None
                                                         else "no_local_archive")
                        if (persist_response and raw_path is not None and type(processor) is extractors.HTMLProcessor
                                and self.config.source_kind == "static_html" and not self.config.trial
                                and not (parser_name or extractor_name or per_url_extract is not None
                                         or self._transformers or extract_sec.get("scene")
                                         or extract_sec.get("embedded_json") or result.request.render)
                                and result.status == 200 and result.final_url == result.request.url):
                            # Producer identity belongs to the host-owned stage receipt, not record evidence.
                            from ..services.storage_backends import LocalObjectStore
                            from ..sources.sources import GenericSource

                            if type(self.source) is GenericSource and type(self.object_store) is LocalObjectStore:
                                summary["builtin_html"] = True
                                summary["input_content_sha256"] = result.content_hash
                                summary["input_material"] = "local_archive_written"
                        if (any(isinstance(transformer, BuiltinAlias) for transformer in self._transformers)
                                and type(processor) is not extractors.HTMLProcessor):
                            raise AliasRejectedError("builtin.copy_missing_alias requires the native HTML processor")
                        outcome = processor.process(result)
                        if (persist_response and type(processor) is extractors.HTMLProcessor
                                and isinstance(outcome, ProcessResult) and outcome.html_fallback_text_truncations):
                            # Count extraction events, not post-filter records. Keep only this run's total.
                            previous = self._html_text_cuts
                            total = previous[1] if previous is not None and previous[0] == run_id else 0
                            self._html_text_cuts = (run_id, total + outcome.html_fallback_text_truncations)
                        if (mode == "json" and self.config.source_kind == "rest" and not self.config.trial
                                and type(processor) is extractors.JSONProcessor and per_url_extract is None
                                and not parser_name and not extractor_name):
                            summary["builtin_json"] = True
                    else:
                        from ..plugins.plugin_subprocess_adapter import SubprocessProcessorAdapter
                        if not isinstance(processor, SubprocessProcessorAdapter):
                            raise ExtractionError("E_CONTRACT: selected record_batch needs a verified subprocess processor")
                        batch = processor.process_batch(result, selection, run_id)
                        outcome = ProcessResult(records=batch.records)
                        plugin_processor = True
                        summary.update(producer=selection[0], dataset=selection[1], batch_version=1)
                    raw_records = len(outcome.records)
                    summary["raw_records"] = raw_records
                    summary["records"] = raw_records
                    self._mark_plan_node(run_id, "decode")
                    self._mark_plan_node(run_id, "parse")
                    confirmed_empty = getattr(outcome, "confirmed_empty", False) is True and not outcome.records
                    diagnostic = getattr(outcome, "extraction_diagnostic", None)
                    if plugin_processor and not outcome.records:
                        # An empty plugin result is not proof that the source has no
                        # matching records; keep it distinct from confirmed_empty.
                        summary["collection_state"] = "plugin_empty"
                        if diagnostic is not None:
                            summary["extraction_diagnostic"] = diagnostic
                    elif confirmed_empty:
                        summary["collection_state"] = "confirmed_empty"
                    elif diagnostic is not None:
                        summary["collection_state"] = "no_match"
                        summary["extraction_diagnostic"] = diagnostic
                    # ★ 2026-12-04 修：**插件返回的 `requests` 此前被直接丢弃**。
                    #   `docs/PLUGIN_CONTRACT.md` 明写 processor 的返回是
                    #   `{"records": [...], "requests": [...], "artifact_path": null}`，
                    #   而管道只读了 records 与 artifact_path 从来没人用 ——
                    #   于是「插件从这一页里发现更多要抓的地址」这条唯一的能力
                    #   **写进了契约、却没有任何代码消费**。
                    #   受影响的是解析器类插件（分页 JSON → 详情页、目录页 → 条目页）。
                    try:
                        _enqueue_processor_requests(self, run_id, result, outcome.requests, summary, page=page)
                    finally:
                        if page is not None:
                            page.hold_counts("extract", summary)
                if diagnostic is not None:
                    if any(isinstance(transformer, BuiltinAlias) for transformer in self._transformers):
                        raise AliasRejectedError("builtin.copy_missing_alias requires complete extracted rows")
                    # No-match does not prove deletion, nor can it replace a good drift baseline.
                    self.state.save_checkpoint(
                        run_id, "record_observation", result.request.fingerprint,
                        {"content_sha256": result.content_hash, "reason": diagnostic["reason"]},
                        status="unverified",
                    )
                    LOGGER.warning("未提取到业务记录（%s），原因：%s",
                                   extractor_name or parser_name or processor_name, diagnostic["reason"])
                    self._emit("after_extract", run_id=run_id, result=result, records=[], count=0,
                               processor=parser_name or extractor_name or processor_name)
                    self._discover_checked(run_id, result, maximum_depth, page=page, discover=discover)
                    return
                if persist_response and batch is None:
                    self.regression_library.capture(
                        result, records=outcome.records, processor=processor_name,
                        replay_supported=not (parser_name or extractor_name or per_url_config is not None),
                    )
                for transformer in self._transformers:
                    if isinstance(transformer, BuiltinAlias):
                        if outcome.requests:
                            raise AliasRejectedError("builtin.copy_missing_alias requires native local HTML rows")
                        outcome.records = transformer.apply(result, outcome.records)
                    else:
                        outcome.records = [transform_record(transformer, record) for record in outcome.records]
                # B-1 证据胶囊：提取后、归一化前（门控 OMNICRAWL_CAPSULE_ENABLED=true）
                # N1：场景基因增强（默认关闭：无 extract.scene 时零行为）
                # 在归一化前补提缺失字段，让增强值经过 _normalize_records 收敛类型
                scene_name = str(extract_sec.get("scene", "") or "")
                item_selector = str(extract_sec.get("item_selector") or "")
                # Only native untransformed HTML items retain the original DOM ordinal.
                # A page-wide fallback is never a substitute for list-row evidence.
                if scene_name and item_selector and (type(processor) is not extractors.HTMLProcessor
                        or parser_name or extractor_name or self._transformers or extract_sec.get("embedded_json")):
                    scene_name = ""
                if scene_name and (item_selector or len(outcome.records) == 1):
                    try:
                        from ..quality.gene_augment import gene_augment_html

                        fields_map = extract_sec.get("fields", {})
                        gene_stats = gene_augment_html(
                            result,
                            outcome.records,
                            fields_map if isinstance(fields_map, dict) else {},
                            scene_name,
                            Path(self.config.workspace) / "scene.sqlite3",
                            item_selector=item_selector,
                        )
                        # ★ 把增强结果**记进指标**：此前返回值被直接丢弃，于是配了
                        #   `extract.scene` 的运行跑完之后，从日志、指标、产物里都读不到
                        #   补提了几条、命中/落空多少 —— 基因池是"择优"闭环，没有读数
                        #   就既无法验收、也无法做对照实验（自适应能力至今停在 Preview
                        #   的原因之一）。指标名沿用本方法既有约定 omnicrawler_*_total。
                        self.metrics.gauge(
                            "omnicrawler_gene_augment_active",
                            1.0 if gene_stats.get("active") else 0.0,
                        )
                        self.metrics.increment(
                            "omnicrawler_gene_augment_fields_total",
                            int(gene_stats.get("augmented", 0)),
                        )
                        self.metrics.increment(
                            "omnicrawler_gene_augment_hits_total", int(gene_stats.get("hit", 0))
                        )
                        self.metrics.increment(
                            "omnicrawler_gene_augment_misses_total", int(gene_stats.get("miss", 0))
                        )
                        self.metrics.increment(
                            "omnicrawler_gene_augment_skipped_no_gene_total",
                            int(gene_stats.get("skipped_no_gene", 0)),
                        )
                        LOGGER.debug("场景基因增强完成：%s", gene_stats)
                    except Exception:  # noqa: BLE001 — 基因增强失败绝不阻断提取
                        LOGGER.warning("基因增强失败：已跳过本次补提")
                # AutoDataCleaner 值清洗：L1 幂等 + L2 规则（quality.normalize，默认开），
                # 在主题筛选前执行，让 enrich/质量评估/导出消费已清洗的值
                self._normalize_records(outcome.records)
                topic_config = self.config.section("selection").get("topic", {})
                if (
                    isinstance(topic_config, dict)
                    and topic_config.get("enabled", False)
                    and topic_config.get("filter_records", True)
                ):
                    before_filter = len(outcome.records)
                    outcome.records = filter_records(outcome.records, topic_config)
                    updated: dict[str, Any] = {"records": len(outcome.records), "raw_records": before_filter,
                                                "filtered_out": before_filter - len(outcome.records)}
                    if before_filter > 0 and not outcome.records:
                        updated["collection_state"] = "filtered_empty"
                    summary.update(updated)
                    step_key = "step:" + result.request.fingerprint
                    existing = self.state.checkpoint(run_id, "extract", step_key)
                    if isinstance(existing, dict) and isinstance(existing.get("payload"), dict):
                        payload = dict(existing["payload"])
                        payload.update(updated)
                        self.state.save_checkpoint(run_id, "extract", step_key, payload,
                                                   status=str(existing.get("status") or "succeeded"))
                # B-2：质量评估使用覆盖后的提取段（fields/quality_threshold/unique_by 同步生效）
                extract_config = extract_sec
                fields = extract_config.get("fields", {})
                if self.state.preserve_reprocess_candidate(
                    run_id, result, outcome.records,
                    fields=fields if isinstance(fields, dict) else None,
                    quality_threshold=float(extract_config.get("quality_threshold", 0.8)),
                    review_policy=str(extract_config.get("review_policy", "recall")),
                    # ★ 2026-11-29：``extract.review_low_confidence`` 此前**零读取点**。
                    #   它被 40+ 个模板引用（``review_low_confidence: true``），
                    #   而「分数低于阈值就进复核」那一支是**无条件**生效的，
                    #   于是把它设成 false 不会有任何效果。
                    review_low_confidence=bool(extract_config.get("review_low_confidence", True)),
                    unique_by=[str(item) for item in extract_config.get("unique_by", [])],
                    force=result.request.meta.get("review_candidates_only") is True,
                ):
                    if discover:
                        self._discover_checked(run_id, result, maximum_depth, page=page, discover=True)
                    return
                # S4.5 P3#137：enrich 增加开关（extract.enrich 默认开，兼容现状）
                # 显式标注：enrich 关闭时的兜底字典与 enrich_records 的返回都是
                # 「名字 → 混合类型」，不加标注 mypy 会推成 dict[str, Any | object]（arg-type 判红）。
                intelligence: dict[str, Any] = (
                    enrich_records(outcome.records, self.config)
                    if extract_config.get("enrich", True)
                    else {
                        "entities_resolved": 0, "near_duplicates": 0,
                        "dedup_compared": 0, "dedup_pair_checks": 0, "dedup_fields": [],
                    }
                )
                self.metrics.increment(
                    "omnicrawler_entities_resolved_total", intelligence["entities_resolved"]
                )
                self.metrics.increment(
                    "omnicrawler_near_duplicate_records_total", intelligence["near_duplicates"]
                )
                # 走查 R1.1：去重判据"没被调用"必须可见 —— 否则 near_duplicates=0 会被读成
                # 「没有重复」（实测曾把 448 条里 400 条重复报成零重复、质量分满分）。
                dedup_compared = int(intelligence.get("dedup_compared", 0))
                self.metrics.increment("omnicrawler_dedup_compared_total", dedup_compared)
                self.metrics.increment("omnicrawler_dedup_candidate_pairs_total", int(intelligence.get("dedup_pair_checks", 0)))
                if outcome.records and dedup_compared == 0:
                    LOGGER.warning(
                        "近似重复判据未参与比对：本页 %d 条记录中没有任何字段可用于比较"
                        "（dedup_fields=%s）——near_duplicates 的 0 不代表「没有重复」",
                        len(outcome.records),
                        intelligence.get("dedup_fields", []),
                    )
                if batch is None and isinstance(fields, dict) and fields:
                    self._stage_quality(run_id, outcome.records, fields, extract_config)
                # A recognized, legitimately empty list has no field samples.
                # Do not overwrite a good drift baseline with its zero field count.
                observation = None if confirmed_empty or batch is not None else self.template_monitor.observe(
                    result,
                    outcome.records,
                    fields if isinstance(fields, dict) else {},
                )
                if observation and observation.invalidated:
                    LOGGER.warning("Template invalidated for %s: %s", result.final_url, observation.suggestions)
                for transformer in self._transformers:
                    if isinstance(transformer, BuiltinAlias):
                        transformer.validate_delivery(outcome.records)
                deduplicate_by = tuple(str(name) for name in extract_config.get("deduplicate_by", []))
                if batch is None:
                    self._capture_capsules(run_id, result, outcome.records, extract_sec)
                    native_occurrence = None
                    if (occurrence_id is not None and type(processor) is extractors.JSONProcessor
                            and not parser_name and not extractor_name and per_url_extract is None
                            and not self._transformers and not scene_name and not extract_sec.get("json_columnar")
                            and isinstance(fields, dict) and fields):
                        from ..core.collection_contract import collection_reference
                        from ..core.utils import json_text

                        rule_sha = hashlib.sha256(json_text(extract_sec).encode()).hexdigest()
                        item_path = collection_reference(extract_sec) or str(extract_sec.get("item_path", "$"))
                        native_occurrence = LocalOccurrence(occurrence_id, result, item_path, tuple(fields), rule_sha)
                    inserted = accept_main_records(
                        self, run_id, result.request, outcome.records, processor=processor_name,
                        deduplicate_by=deduplicate_by, response=result, occurrence=native_occurrence,
                        write_records=write_records,
                    )
                    if outcome.records:
                        for field_name in (fields if isinstance(fields, dict) else {}):
                            self._mark_plan_node(run_id, "project:" + str(field_name))
                        self._mark_plan_node(run_id, "merge")
                        self._mark_plan_node(run_id, "validate")
                    # Observation for the optional run-local ranker: only newly
                    # accepted unique records count, never repeated entities.
                    result.meta["_accepted_new_records"] = int(inserted)
                    learning = getattr(self, "priority_learning", None)
                    if learning is not None:
                        result.meta["_accepted_new_entities"] = learning.count_new_entities(
                            outcome.records, deduplicate_by, int(inserted),
                        )
                    if feedback is not None and seen_keys is not None and persist_response and discover:
                        from ..sources.sources import GenericSource

                        eligible = (type(self.source) is GenericSource and type(processor) is extractors.HTMLProcessor
                                    and not parser_name and not extractor_name and per_url_extract is None
                                    and not self._transformers and not scene_name
                                    # Remember the key even if current template drift vetoes this nomination.
                                    and _accepted_detail(result, outcome.records, fields, deduplicate_by, seen_keys)
                                    and (observation is None or not observation.invalidated)
                                    and inserted == 1
                                    and self.robots.cached_explicitly_allows(result.final_url))
                else:
                    request = batch.bind_accepted(outcome.records)
                    # Keep accepted field-quality facts in the same SQLite
                    # transaction as the producer receipt; no mirror or notice.
                    with self.state.record_stage_transaction():
                        if isinstance(fields, dict) and fields:
                            self._stage_quality(run_id, outcome.records, fields, extract_config)
                        accept_main_records(self, run_id, request, outcome.records, processor=processor_name,
                                            deduplicate_by=(IDENTITY_FIELD,), producer_digest=batch.proof["entry_sha256"],
                                            occurrence=(LocalOccurrence(occurrence_id, result)
                                                        if occurrence_id is not None else None))
                        if outcome.records:
                            for field_name in (fields if isinstance(fields, dict) else {}):
                                self._mark_plan_node(run_id, "project:" + str(field_name))
                            self._mark_plan_node(run_id, "merge")
                            self._mark_plan_node(run_id, "validate")
                self._emit(
                    "after_extract",
                    run_id=run_id,
                    result=result,
                    records=outcome.records,
                    count=len(outcome.records),
                    processor=parser_name or extractor_name or processor_name,
                )
            except Exception as exc:
                if selection is not None:
                    # Do not expose plugin-controlled exceptions or business fields.
                    reason = "unsupported_env" if str(exc).startswith("E_UNSUPPORTED_ENV:") else "batch_rejected"
                    with self.state.record_stage_transaction():
                        self.state.save_checkpoint(run_id, "plugin_batch_error", result.request.fingerprint,
                                                   {"reason": reason}, status="failed")
                        self.state.save_checkpoint(run_id, "plugin_batch_delivery", "required",
                                                   {"reason": reason}, status="failed")
                    raise ExtractionError(f"插件记录批次未交付：{reason}") from None
                if isinstance(exc, (AliasRejectedError, CollectionContractMismatchError)):
                    raise
                raise ExtractionError(f"{type(exc).__name__}: {exc}") from exc

        # === Stage: Discover ===
        self._discover_checked(run_id, result, maximum_depth, page=page, discover=discover,
                               feedback=feedback if eligible else None)

    def _reuse_notification_observation(self, run_id: str, result: FetchResult) -> bool:
        from ..services.record_notifications import notification_binding

        notice = notification_binding(self.config)
        if notice is None:
            return self.state.reuse_record_observation(run_id, result)
        updates = self.config.section("updates")
        return self.state.reuse_record_observation(
            run_id, result, notification=notice,
            identity_fields=tuple(updates.get("identity_fields", [])),
            ignored_fields=set(updates.get("ignored_fields", ["fetched_at", "updated_at", "crawl_time", "timestamp"])),
        )

    def _discover_checked(
        self, run_id: str, result: FetchResult, maximum_depth: int, *, discover: bool,
        feedback: dict[str, str] | None = None, page: PageCommit | None = None,
    ) -> None:
        try:
            with self.state.observed_step(run_id, "discover", result.request.fingerprint,
                                          parent_id="fetch:" + result.request.fingerprint) as summary:
                try:
                    self._enqueue_discovered(result, maximum_depth, discover=discover, summary=summary,
                                             run_id=run_id, feedback=feedback, page=page)
                    self._mark_plan_node(run_id, "discover")
                    collection = result.meta.get("collection", {})
                    if collection:
                        summary["browser_collection"] = collection
                        if collection.get("completeness") != "complete":
                            raise ValueError("虚拟列表只获得部分记录；不能确认已完整遍历")
                    if result.meta.get("pagination_diagnostic", {}).get("stop_reason") == "invalid_pagination_response":
                        raise ValueError("分页响应无法解析；不能确认已完整遍历")
                finally:
                    summary.update(result.meta.get("pagination_diagnostic", {}))
                    if page is not None:
                        page.hold_counts("discover", summary)
            if result.request.meta.get("rediscover") is True:
                (page or self.state).clear_discovery_retry(result.request.fingerprint)
        except Exception as exc:
            raise ExtractionError(f"{type(exc).__name__}: discovery failed") from exc

    def _enqueue_discovered(
        self,
        result: FetchResult,
        maximum_depth: int,
        *,
        discover: bool, summary: dict[str, Any] | None = None, run_id: str | None = None,
        feedback: dict[str, str] | None = None, page: PageCommit | None = None,
    ) -> None:
        """按统一的主题与作用域规则发现并入队子请求。"""
        summary = summary if summary is not None else {}
        summary.update(discovered=0, enqueued=0, rejected=0, duplicates=0)
        if not discover:
            summary["stop_reason"] = "discovery_disabled"
            return
        edges: list[dict[str, Any]] = []
        depth_limited = result.request.depth >= maximum_depth
        if depth_limited:
            summary["stop_reason"] = "depth_limit"
        try:
            for child in self.source.discover(result):
                summary["discovered"] += 1
                root = child.meta.get("root_url")
                allowed, reason = self.scope.allowed(child.url, str(root) if root else None)
                topic_config = self.config.section("selection").get("topic", {})
                strict_prefilter = isinstance(topic_config, dict) and bool(
                    topic_config.get("strict_link_prefilter", False)
                )
                if not allowed:
                    decision = "scope_rejected"
                elif depth_limited:
                    decision, reason = "depth_limit", "crawl.max_depth"
                elif (self.config.source_kind == "focused" and strict_prefilter and child.kind == "page"
                      and not _strict_focus_link(result, child, self.config.section("crawl").get("focus_keywords"))):
                    decision, reason = "topic_prefilter", "selection.topic.strict_link_prefilter"
                elif (page.enqueue_source(child, result.final_url,
                                          result.meta.get("pagination_diagnostic", {}).get("next_request_sha256"))
                      if page is not None else self.state.enqueue(child)):
                    decision, reason = "enqueued", ""
                    if (feedback is not None and len(feedback) < 32
                            and _detail_peer(result.final_url, child, self.config.section("crawl")["priority_detail_paths"])
                            and self.robots.cached_explicitly_allows(child.url)):
                        feedback[child.fingerprint] = child.url
                        reason = "accepted_detail_peer_candidate"
                else:
                    decision, reason = "duplicate", "already in frontier"
                summary[{"enqueued": "enqueued", "duplicate": "duplicates"}.get(decision, "rejected")] += 1
                edges.append({
                    "fingerprint": child.fingerprint, "url": child.url, "kind": child.kind,
                    "depth": child.depth, "decision": decision, "reason": reason,
                    "parent_fingerprint": result.request.fingerprint, "parent_url": result.final_url,
                })
            for filtered in result.meta.get("discovery_filtered_links", []):
                summary["discovered"] += 1
                summary["rejected"] += 1
                edges.append({**filtered, "parent_fingerprint": result.request.fingerprint, "parent_url": result.final_url})
        finally:
            if run_id is not None:
                (page or self.state).save_discovery_edges(run_id, result.request.fingerprint, edges)

    def _per_url_extract_override(
        self, result: FetchResult
    ) -> tuple[dict[str, Any] | None, Any | None]:
        """B-2 闸门：命中 ``source.seed_template_overrides`` 时返回覆盖后的提取配置。

        Returns:
            ``(extract_sec, temp_config)``：
            - 命中：``extract_sec`` 为「覆盖模板 extract 段 ⊕ 基础 extract 段」的合并结果
              （模板优先，base 未定义字段保留）；``temp_config`` 为仅本条文档生效的
              临时 AppConfig（供 ``_processor(config=...)`` 构建独立实例）。
            - 未命中 / 模板缺失 / 应用失败：``(None, None)``，调用方按原逻辑使用共享
              ``self.config``。

        线程安全：全程只读 ``self.config`` 并新建临时对象，不改共享状态，多线程抓取下安全。
        """
        raw_source = self.config.raw.get("source", {})
        if not isinstance(raw_source, dict):
            return None, None
        overrides = raw_source.get("seed_template_overrides", {})
        if not isinstance(overrides, dict) or not overrides:
            return None, None
        # 先按原始请求 URL 匹配（种子页/重定向前的 URL），再按最终 URL 兜底
        template_id = overrides.get(result.request.url)
        if template_id is None:
            template_id = overrides.get(result.final_url)
        if not template_id or not str(template_id).strip():
            return None, None
        template_id = str(template_id).strip()
        url = result.request.url or result.final_url
        try:
            from dataclasses import replace as _replace

            from ..core.utils import deep_merge
            from ..templates.template_catalog import bundled_template_catalog, user_template_dirs

            catalog = bundled_template_catalog(user_template_dirs(self.config.root))
            record = catalog.get(template_id)
            if record is None:
                LOGGER.warning("per-URL 覆盖模板 %r 不存在，URL %s 按默认提取", template_id, url)
                return None, None
            rendered = catalog.render(record, {"seed_url": url}, strict=False)
            tpl_extract = rendered.get("extract", {})
            if not isinstance(tpl_extract, dict):
                tpl_extract = {}
            merged = deep_merge(
                self.config.section("extract"), _strip_placeholders(tpl_extract)
            )
            temp_raw = dict(self.config.raw)
            temp_raw["extract"] = merged
            temp_config = _replace(self.config, raw=temp_raw)
            return merged, temp_config
        except Exception as exc:  # noqa: BLE001 —— 覆盖失败不阻断采集，回退默认提取
            LOGGER.warning("per-URL 覆盖 %s 应用失败，回退默认提取：%s", url, exc)
            return None, None

    def _capture_capsules(
        self,
        run_id: str,
        result: FetchResult,
        records: list[Any],
        extract_sec: dict[str, Any],
    ) -> None:
        """B-1 证据胶囊埋点：为每个字段的提取动作写一条胶囊（默认关闭）。

        门控：环境变量 ``OMNICRAWL_CAPSULE_ENABLED=true``。胶囊目录 = state 库
        同目录 ``capsules/``（与 replay 默认一致）。记录原始提取输入（URL/规则）
        与输出（dom_hash/值/证据），供 ``omnicrawler timeline`` 查看与
        ``omnicrawler replay`` 限定重放。任何异常只 warning，绝不阻断采集。
        """
        import os

        if str(os.environ.get("OMNICRAWL_CAPSULE_ENABLED", "")).casefold() != "true":
            return
        try:
            from hashlib import sha256

            from ..state.capsule_store import Capsule, CapsuleStore

            fields = extract_sec.get("fields", {})
            if not isinstance(fields, dict) or not fields:
                return
            store = CapsuleStore(Path(self.state.path).parent / "capsules")
            dom_hash = sha256(result.body).hexdigest()
            item_selector = str(extract_sec.get("item_selector", "") or "")
            from ..core.record_storage_identity import storage_identity

            response_rows = self.state.rows(
                "SELECT id FROM responses WHERE run_id=? AND request_fingerprint=? AND content_sha256=? ORDER BY id DESC LIMIT 1",
                (run_id, result.request.fingerprint, dom_hash),
            )
            response_id = response_rows[0]["id"] if response_rows else None
            rule_hash = sha256(json.dumps(extract_sec, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()
            capsules = []
            for record_index, record in enumerate(records, 1):
                data = getattr(record, "data", {})
                evidence = getattr(record, "evidence", {})
                if not isinstance(data, dict):
                    continue
                item_index = evidence.get("item", record_index) if isinstance(evidence, dict) else record_index
                record_id, _stable = storage_identity(run_id, result.request, record, record_index,
                    tuple(str(name) for name in extract_sec.get("deduplicate_by", [])))
                if isinstance(evidence, dict):
                    evidence["_provenance"] = {"run_id": run_id, "response_id": response_id,
                                               "record_id": record_id, "record_index": record_index,
                                               "item_index": item_index, "content_sha256": dom_hash,
                                               "rule_hash": rule_hash}
                for field_name, rule in fields.items():
                    trace = evidence.get(field_name) if isinstance(evidence, dict) else None
                    capsule = Capsule(
                    run_id=run_id,
                    action_type="extract_field",
                    action_name=str(field_name),
                    input={
                        "url": result.final_url,
                        "item_selector": item_selector,
                        "rule": rule,
                        "task_id": self.config.section("project").get("task_id", self.config.project_name),
                        "response_id": response_id,
                        "request_fingerprint": result.request.fingerprint,
                        "record_id": record_id,
                        "record_index": record_index,
                        "item_index": item_index,
                        "extract_config": extract_sec,
                        "headers": {"content-type": result.headers.get("content-type", "")},
                        "rule_hash": rule_hash,
                    },
                    output={
                        "dom_hash": dom_hash,
                        "value": data.get(field_name),
                        "normalization": evidence.get("_normalization", {}).get(field_name) if isinstance(evidence, dict) else None,
                        "quality": evidence.get("_quality") if isinstance(evidence, dict) else None,
                        "trace": trace,
                    },
                    code_location="omnicrawler.pipeline._extract:_handle_result",
                )
                    capsules.append(capsule)
            capture = store.append_many(run_id, capsules)
            result.meta["capsule_capture"] = capture
            self.metrics.increment("omnicrawler_capsules_captured_total", capture["written"])
            self.metrics.increment("omnicrawler_capsules_omitted_total", capture["omitted"])
            if capture["omitted"]:
                LOGGER.warning("证据胶囊达到容量限制，未保存 %s 条字段动作", capture["omitted"])
        except Exception as exc:  # noqa: BLE001 —— 埋点失败不阻断采集
            LOGGER.warning("证据胶囊埋点跳过：%s", exc)

    def _normalize_records(self, records: list[Any]) -> None:
        """值级清洗（AutoDataCleaner 借鉴）：按 quality.normalize 配置执行。

        任何异常都只记 warning，绝不阻断采集主流程。reprocess 复用
        _handle_result 路径，自动获得相同清洗。
        """
        quality_cfg = self.config.section("quality")
        norm_cfg = quality_cfg.get("normalize", {})
        if not isinstance(norm_cfg, dict) or not norm_cfg.get("enabled", True):
            return
        if not records:
            return
        try:
            from ..quality.normalizers import normalize_records, policy_from_config

            fields = self.config.section("extract").get("fields", {})
            report = normalize_records(
                records,
                fields=fields if isinstance(fields, dict) else None,
                policy=policy_from_config(norm_cfg),
                identity_fields=tuple(self.config.section("updates").get("identity_fields", ())),
            )
            if report.total_changed:
                LOGGER.debug(
                    "值归一化：%d 个单元格变更（L1=%s L2=%s）：%s",
                    report.total_changed,
                    report.enabled_l1,
                    report.enabled_l2,
                    {f.name: f.kind for f in report.fields if f.changed_cells},
                )
        except Exception as exc:  # noqa: BLE001 —— 清洗失败不阻断采集
            LOGGER.warning("值归一化跳过：%s", exc)

    def _stage_quality(
        self,
        run_id: str,
        records: list[Any],
        fields: dict[str, Any],
        extract_config: dict[str, Any],
    ) -> None:
        """Run quality assessment on extracted records and record metrics."""
        quality_summary = assess_records(
            records,
            fields,
            float(extract_config.get("quality_threshold", 0.8)),
            [str(item) for item in extract_config.get("unique_by", [])],
            review_policy=str(extract_config.get("review_policy", "recall")),
            review_low_confidence=bool(extract_config.get("review_low_confidence", True)),
        )
        self.metrics.increment("omnicrawler_review_required_total", quality_summary["review_required"])
        self.metrics.increment("omnicrawler_duplicate_records_total", quality_summary["duplicates"])
        self.metrics.increment("omnicrawler_anomalies_total", quality_summary["anomalies"])
        self.state.add_quality_stats(run_id, quality_summary["field_stats"])
        for field_name, values in quality_summary["field_stats"].items():
            self.metrics.increment(
                "omnicrawler_field_present_total", values["present"], field=field_name
            )
            self.metrics.increment(
                "omnicrawler_field_missing_total",
                values["total"] - values["present"],
                field=field_name,
            )
            self.metrics.increment(
                "omnicrawler_field_invalid_total",
                values["present"] - values["valid"],
                field=field_name,
            )
