"""Run mixin: main crawl loop, reprocessing entry point and stream mode."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import sqlite3
import time
from collections import Counter, deque
from collections.abc import Callable
from concurrent.futures import ALL_COMPLETED, FIRST_COMPLETED, CancelledError, Future, wait
from contextlib import nullcontext
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..core.builtin_alias import AliasRejectedError, BuiltinAlias
from ..core.comparison_scope import _comparison_scope as _comparison_scope
from ..core.config_identity import config_identity_digest
from ..core.errors import (
    BrowserNavigationIncompleteError,
    CollectionContractMismatchError,
    ExtractionError,
    PolicyBlockedError,
    TaskQuotaExhaustedError,
    TaskRequestBudgetExhaustedError,
    TaskStoppedError,
    describe_error,
)
from ..core.export_policy import configured_exporters, retain_verified_previous_requested
from ..core.models import CrawlRequest, ExtractedRecord, FetchResult
from ..core.native_sse_policy import native_sse_response_policy, require_native_sse_request
from ..extraction import extractors
from ..fetching.domain_semaphore import _resolve_scope
from ..fetching.streams import collect_sse, collect_websocket
from ..fetching.sync_deadline import SourceReadWindowExpired
from ..pipeline_ops.browser_selection import require_resume_selection, selection_binding
from ..pipeline_ops.local_seed_admission import KEY as LOCAL_ADMISSION_KEY
from ..pipeline_ops.local_seed_admission import STAGE as LOCAL_ADMISSION_STAGE
from ..pipeline_ops.local_seed_admission import require_complete_local_admission
from ..pipeline_ops.pdf_stage import after_pdf_stage, run_pdf_stage
from ..pipeline_ops.plan_execution import mark_plan_node
from ..pipeline_ops.record_batch_delivery import batch_input_manifest
from ..pipeline_ops.run_limits import STREAM_SOURCE_KINDS, page_limit, stream_event_capacity, stream_limits
from ..plugins.plugin_runtime import prepare_request, transform_record
from ..runtime.live_concurrency import MACHINE_SAMPLE_SECONDS, admission_from_tuning, local_resource_pressure
from ..runtime.resource_profiles import effective_concurrency
from ..runtime.resources import ResourceLimitError
from ..runtime.user_priority import local_user_priority_signals
from ..security.paths import require_workspace_path
from ..security.policy import is_private_target
from ..services.progress import ProgressTracker, StageSpec, TaskProgressEvent
from ..state.page_commit import PageCommit
from ..state.state_store_queue import PaginationTurns
from ._mixin_base import _PipelineBase
from ._reprocess_source import archived_content_type, latest_source_archives
from .delivery_cutoff import DeliveryCutoff, DeliveryWorkspaceLimitError
from .feedback_rotation import FeedbackRotation
from .ordered_sse import OrderedSse
from .record_ingress import accept_main_records, accept_stream_records, pending_sink_options
from .submission_budget import allowed_submission_roles, submission_role, validate_role_reserves

LOGGER = logging.getLogger("omnicrawler")


class _IncompleteReprocessError(Exception):
    """Abort the derived SQLite writes when one or more archives fail."""


# Pipeline 四阶段权重（归一化后即 10% / 40% / 30% / 20%）
_PIPELINE_STAGES = (
    StageSpec(name="ingest",  weight=1.0, display_name="种子入队（Ingest）", has_items=True),
    StageSpec(name="fetch",   weight=4.0, display_name="页面抓取（Fetch）",  has_items=True),
    StageSpec(name="extract", weight=3.0, display_name="结构化提取（Extract）", has_items=True),
    StageSpec(name="export",  weight=2.0, display_name="结果导出（Export）",  has_items=False),
)


if TYPE_CHECKING:
    from ..templates.launch_receipt import VerifiedLocalTemplateLaunch


class _PipelineRun(_PipelineBase):
    _drain_retired = False

    def _record_interrupted_delivery(
        self, cutoff: DeliveryCutoff, processed: int, tracker: ProgressTracker,
    ) -> None:
        # Success of the files does not imply completion of the remaining run.
        # Do not send stop to a new generation, repeat hooks or finish twice.
        receipt = cutoff.confirmed
        owner = cutoff.current_owner()
        if receipt is None or owner is None:
            return
        run_id = cutoff.run_id
        verified = False
        try:
            verified = owner and receipt.matches(self.state, run_id, self.workspace, cutoff.generation)
        finally:
            # Re-evaluate ownership after reading the files. A second interrupt
            # propagates, but cannot turn an unverified receipt into success.
            stats = self.state.stats(run_id)
            owner = cutoff.current_owner()
            if owner is not None:
                committed = verified and owner
                export: dict[str, Any] = {"run_id": run_id, "delivery_outcome": {
                    "status": "succeeded" if committed else "unknown",
                    "primary": "default", "reason": "interrupted_after_commit" if committed else "interrupted_unverified",
                    "publication": {"status": "committed" if committed else "unknown"},
                }}
                if committed:
                    export["files"] = receipt.result["files"]
                summary = {"run_id": run_id, "status": "cancelled", "processed": processed,
                           **stats, "export": export}
                try:
                    if owner:
                        self._write_pipeline_summary(summary)
                except OSError:
                    summary.pop("pipeline_summary", None)
                    summary["pipeline_summary_status"] = "unavailable"
                    raise
                finally:
                    self.state.finish_run(run_id, "cancelled", summary)
                    tracker.cancel()

    def _diagnostic_config_digest(self) -> str:
        from ..templates.capture import config_digest
        return config_digest(self.config)

    def _execution_plan(self, *, max_pages: int, max_requests: int) -> dict[str, Any]:
        from ..pipeline_ops.plan_compiler import compile_task_plan
        from ..pipeline_ops.task_ir import TaskIR

        try:
            plan = compile_task_plan(TaskIR.from_config(self.config.raw))
        except (ValueError, TypeError, KeyError, OverflowError):
            return {}  # Diagnostics must not change an ordinary Pipeline outcome.
        if plan.conflicts:
            return {}
        return {"plan_hash": plan.plan_hash, "plan_version": plan.plan_version,
                "max_pages": max_pages, "max_requests": max_requests,
                "mode": "read_only_trial" if self.config.trial else "standard",
                "nodes": [node["id"] for node in plan.nodes],
                "environment_lock": plan.environment_lock}

    def _mark_plan_node(self, run_id: str, node_id: str) -> None:
        plan_hash = getattr(self, "_active_plan_hash", "")
        if not plan_hash:
            return
        if node_id in self._marked_plan_nodes:
            return
        mark_plan_node(self.state, run_id, plan_hash, node_id)
        self._marked_plan_nodes.add(node_id)

    def _local_page_commit(self) -> bool:
        """Only a local built-in pipeline can safely redo unacknowledged extraction."""
        from ..services.record_sinks import RecordSinkManager
        from ..services.storage_backends import LocalObjectStore
        from ..sources.sources import GenericSource

        source, extract = self.config.section("source"), self.config.section("extract")
        mode = extract.get("mode")
        if not isinstance(mode, str):
            return False
        processor = {"html": extractors.HTMLProcessor, "json": extractors.JSONProcessor}.get(mode)
        return (self._local_page_resources and type(self.source) is GenericSource
                and self.config.source_kind in {"rest", "crawl", "focused", "static_html"}
                and str(source.get("method") or "GET").upper() == "GET" and not source.get("payload")
                and all(isinstance(seed, str) for seed in source.get("seeds", []))
                and not source.get("seed_template_overrides") and self._auth_provider is None
                and type(self.object_store) is LocalObjectStore
                and type(self.record_sinks) is RecordSinkManager and not self.record_sinks.sinks
                and not self.config.section("storage").get("records", {}).get("backends")
                and not self.config.section("updates").get("notifications", {}).get("enabled")
                and not self._transformers and not self.registry.task_plugins
                and not self.registry.hooks.get("after_extract") and not extract.get("scene")
                and not extract.get("parser") and not extract.get("extractor")
                and processor is not None and self.registry.processors.get(mode) is processor)

    def _cursor_method_binding(self) -> dict[str, Any]:
        """Only the actual built-in route can create a formal capture reference."""
        if self.config.trial or self.config.source_kind != "rest" or self.config.section("extract").get("mode") != "json":
            return {}
        from .._version import __version__
        from ..pipeline_ops.plan_compiler import compile_task_plan
        from ..pipeline_ops.task_ir import TaskIR
        from ..sources.sources import GenericSource
        from .exporters import export_all

        pagination = self.config.section("source").get("pagination")
        if (type(self.source) is not GenericSource or self.registry.exporters.get("default") is not export_all
                or not isinstance(pagination, dict) or pagination.get("type") != "cursor"):
            return {}
        try:
            plan = compile_task_plan(TaskIR.from_config(self.config.raw))
        except (ValueError, TypeError, KeyError, OverflowError):
            return {}  # A diagnostic must not change the outcome of an ordinary run.
        return {"cursor_method": {"format": 1, "core": __version__, "plan_hash": plan.plan_hash}}

    def run(
        self,
        *,
        resume: bool = False,
        retry_failed: bool = False,
        retry_batch_from: str | None = None,
        max_pages: int | None = None,
        run_pdf: bool | None = None,
        callback: Callable[[str, dict[str, Any]], None] | None = None,
        should_stop: Callable[[], bool] | None = None,
        on_progress: Callable[[TaskProgressEvent], None] | None = None,
        _template_launch: VerifiedLocalTemplateLaunch | None = None,
    ) -> dict[str, Any]:
        """Execute the full crawl pipeline and return the export summary.

        Args:
            resume: Continue from the last checkpoint instead of seeding fresh.
            retry_failed: Re-enqueue previously failed requests before crawling.
            max_pages: Override ``crawl.max_pages`` for this run.
            run_pdf: Force-enable or force-disable the PDF post-processing stage.
            callback: Optional legacy progress callback receiving ``(event, details)``.
            should_stop: Optional predicate; returning ``True`` cancels the run.
            on_progress: New unified progress event callback.  Each
                ``TaskProgressEvent`` covers stage weights (Ingest 10% / Fetch 40% /
                Extract 30% / Export 20%), EMA ETA and per-document item counts.

        Returns:
            The assembled run summary dict, including export results.
        """
        if self.config.section("crawl").get("overlap_export") is True:
            from .exporters import export_all

            if (self.config.source_kind in STREAM_SOURCE_KINDS or retry_batch_from is not None
                    or configured_exporters(self.config.section("outputs")) != ["default"]
                    or self.registry.exporters.get("default") is not export_all):
                raise ValueError("并行导出仅支持普通抓取与内置 JSONL 导出器")
        if _template_launch is not None and (
            resume or retry_failed or retry_batch_from is not None or max_pages is not None
            or run_pdf is not None or self.config.trial or self.config.source_kind != "file"
        ):
            raise ValueError("已验模板启动仅支持新建本地文件任务")
        native_alias = next((item for item in self._transformers if isinstance(item, BuiltinAlias)), None)
        if native_alias and (resume or retry_failed or retry_batch_from is not None or run_pdf is True
                             or max_pages not in (None, 1)):
            raise AliasRejectedError("builtin.copy_missing_alias requires a fresh one-page local run")
        if self._task_request_cap is not None and (retry_batch_from is not None or run_pdf is True):
            raise ValueError("任务级请求额度不支持批次补跑或额外文档下载")
        if self._native_sse_response_policy is not None and (
            resume or retry_failed or retry_batch_from is not None or run_pdf is True
        ):
            raise ValueError("原生 SSE 响应流额度仅支持新观察，不支持续跑、补跑或额外下载")
        if retry_batch_from is not None:
            require_complete_local_admission(self.state)
            if self._drain_retired or getattr(self, "_close_requested", False):
                raise RuntimeError("上一轮读取仍在收尾；请关闭管线后重新打开工作区")
            if resume or retry_failed or max_pages is not None or run_pdf is not None:
                raise ValueError("显式批次补跑不能与 resume、retry_failed、max_pages 或 run_pdf 合并")
            from ..pipeline_ops.record_batch_retry import run_failed_inputs

            return run_failed_inputs(self, retry_batch_from, callback=callback, should_stop=should_stop)
        required_batch = "plugin_batch" in self.config.section("extract")
        native_local = False
        if self.config.source_kind == "file" and self.config.section("source").get("local_files") is not None:
            from ..sources.sources import GenericSource

            native_local = type(self.source) is GenericSource
        if resume or retry_failed or not native_local:
            require_complete_local_admission(self.state)
        if resume or retry_failed:
            from ..pipeline_ops.record_batch_delivery import require_partial_recovery_allowed

            require_partial_recovery_allowed(self.config, self.state)
            from ..services.verified_delivery import require_no_pending_delivery_custody

            require_no_pending_delivery_custody(self.config)
        crawl = self.config.section("crawl")
        limit = page_limit(crawl, max_pages)
        if self._drain_retired or getattr(self, "_close_requested", False):
            raise RuntimeError("上一轮超时请求仍由该管线隔离收尾；请关闭管线后重新打开工作区")
        if self.config.source_kind in STREAM_SOURCE_KINDS:
            return self._run_stream(
                max_pages=limit,
                resume=resume or retry_failed,
                callback=callback,
                should_stop=should_stop,
                on_progress=on_progress,
            )
        if self.config.source_kind == "redis":
            raise RuntimeError("Redis分布式模式请使用 omnicrawler.redis_frontier.RedisFrontier；参见 docs/DISTRIBUTED.md")
        if self.config.source_kind == "scrapy":
            from ..sources.frameworks import run_scrapy
            return run_scrapy(self.config, should_stop=should_stop)

        max_requests = int(crawl.get("max_requests", max(1, limit * 5)))
        if max_requests < 1:
            raise ValueError(f"max_requests 不能小于 1: {max_requests}")
        if resume and max_pages is None:
            task_id = str(self.config.section("project").get("task_id", ""))
            task_key = "id:" + task_id if task_id else "legacy:" + self.config.project_name
            prior_rows = self.state.rows(
                "SELECT COUNT(*) AS n FROM responses r "
                "JOIN runs rr ON rr.run_id=r.run_id "
                "JOIN run_identities i ON i.run_id=r.run_id "
                "WHERE i.task_key=? AND rr.status IN ('cancelled','retrying','paused','running')",
                (task_key,),
            )
            prior_used = int(prior_rows[0]["n"]) if prior_rows else 0
            if prior_used:
                limit = max(0, limit - prior_used)
                max_requests = max(0, max_requests - prior_used)
                if max_requests < 1:
                    raise ValueError("续跑没有剩余的请求额度")
        if getattr(self, "priority_learning", None) is not None and (
            resume or retry_failed or retry_batch_from is not None
        ):
            # The model is run-local. A resumed/retried run must not mix a new
            # model's scores with priorities persisted by an earlier run.
            LOGGER.info("priority_learning 仅支持新运行；续跑/补跑本轮停用学习排序")
            if hasattr(self.source, "priority_learning"):
                self.source.priority_learning = None
            self.priority_learning = None
        role_reserves = validate_role_reserves(crawl.get("role_request_reserves"), max_requests)
        updates = self.config.section("updates")
        reset_all = (
            self.config.source_kind == "incremental"
            or bool(updates.get("enabled") and updates.get("revisit_completed", True))
        ) and not resume
        source_pagination = self.config.section("source").get("pagination", {})
        # ★ 2026-12-04：`link-header` 与游标一样是「派生请求」——下一页由上一页
        #   的响应决定，不是预先生成的种子。若不在这里重置，**第二轮起上一轮的
        #   第 2..N 页会被当成"已抓过"**，新一轮只更新第一页，而运行照样"成功"。
        dependent_pages = isinstance(source_pagination, dict) and (
            bool(source_pagination.get("next_path"))
            or str(source_pagination.get("type") or "").strip().lower() in {"link-header", "link", "link_header"}
        )
        reset_api_pagination = not resume and (self.config.source_kind == "site_oai_pmh" or dependent_pages)
        if native_alias:
            from ..sources.sources import GenericSource

            if type(self.source) is not GenericSource or reset_all or reset_api_pagination:
                raise AliasRejectedError("builtin.copy_missing_alias refuses source replacement or frontier reset")
            native_alias.require_idle_frontier(self.state)
        selection = selection_binding(self.config)
        local_seeds: list[CrawlRequest] | None = None
        local_admission: dict[str, int | str] | None = None
        if native_local and not resume:
            local_seeds = self.source.seed()
            assert local_seeds is not None
            local_admission = batch_input_manifest(request.fingerprint for request in local_seeds)
            require_complete_local_admission(self.state, restart=(self.config, str(local_admission["sha256"])))
        if resume or retry_failed:
            require_resume_selection(self.state, selection, retry_failed=retry_failed,
                                     reset_all=reset_all, reset_api_pagination=reset_api_pagination)
        sample_seed_requests: list[CrawlRequest] | None = None
        if (not native_local and not resume and not retry_failed and not self.config.trial
                and self.config.section("http").get("route_sampling") is True):
            sample_seed_requests = list(self.source.seed())
        # 进度协议初始化：task_id 先用 project_name，run_id 生成后再补
        tracker_task_id = ""
        try:
            tracker_task_id = str(self.config.project_name)
        except Exception:  # noqa: BLE001
            tracker_task_id = ""
        tracker = ProgressTracker(
            list(_PIPELINE_STAGES),
            task_id=tracker_task_id,
            on_event=on_progress,
        )

        # === Stage: Dispatch ===
        limited = bool(self.egress.maximum_requests or self.egress.maximum_bytes)
        previous_budget = self._prior_budget() if resume or retry_failed else None
        task_budget = self._scoped_request_budget(previous_budget)
        if task_budget is not None:
            previous_budget = task_budget
        start_details = _template_launch.start_details(self.config) if _template_launch is not None else None
        self.resource_guard.check(force=True)
        control = self.run_control.reset()
        self.egress.reconnect_task()
        with self.state.record_stage_transaction() if required_batch or local_admission is not None else nullcontext():
            run_id = (
                self._start_budgeted_run(resume=resume, task_budget=task_budget, _template_launch_details=start_details)
                if start_details is not None else self._start_budgeted_run(resume=resume, task_budget=task_budget)
            )
            if required_batch:
                self.state.save_checkpoint(run_id, "plugin_batch_delivery", "required",
                                           {"reason": "awaiting_acceptance"}, status="pending")
            if local_admission is not None:
                self.state.save_checkpoint(run_id, LOCAL_ADMISSION_STAGE, LOCAL_ADMISSION_KEY,
                                           local_admission, status="pending")
        self.registry.bind_plugin_run(run_id)
        tracker._task_id = run_id
        tracker.start()
        setup_started = time.monotonic()
        try:
            if limited:
                self._bind_request_budget(run_id, previous_budget, scoped=task_budget is not None)
            if callback and self.state.working_records_enabled:
                callback("working_run_started", {"run_id": run_id})
            self._emit("before_run", run_id=run_id, resume=resume, retry_failed=retry_failed)
            if sample_seed_requests:
                try:
                    from ._route_sampling import sample_route_evidence
                    sample_route_evidence(self, sample_seed_requests, run_id)
                except Exception as exc:  # sampling is optional; keep the default route
                    LOGGER.warning("路线配对采样未完成，保留默认路径: %s", exc, exc_info=True)
            commit_pages = dependent_pages and self._local_page_commit()
            if local_seeds is not None:
                tracker.begin_stage("ingest")
                # A restart either sees all admissions and their checkpoint, or
                # neither. Do not call progress/plugin code under the write lock.
                with self.state.record_stage_transaction():
                    self.state.prepare_cycle(
                        reset_all=reset_all,
                        reset_api_pagination=reset_api_pagination,
                        browser_selection=selection,
                    )
                    if retry_failed:
                        self.state.retry_failed()
                    for request in local_seeds:
                        self.state.enqueue(request, force=True)
                    assert local_admission is not None
                    if required_batch:
                        self.state.save_checkpoint(run_id, "plugin_batch_inputs", "selection", local_admission)
                    self.state.save_checkpoint(run_id, LOCAL_ADMISSION_STAGE, LOCAL_ADMISSION_KEY, local_admission)
                tracker.set_item_progress(len(local_seeds), len(local_seeds))
            else:
                self.state.prepare_cycle(
                    reset_all=reset_all,
                    reset_api_pagination=reset_api_pagination,
                    browser_selection=selection,
                )
                if retry_failed:
                    self.state.retry_failed()
                if not resume:
                    tracker.begin_stage("ingest")
                    seeds_seen = 0
                    selected_inputs: set[str] = set()
                    for request in (sample_seed_requests if sample_seed_requests is not None
                                    else self.source.seed()):
                        if required_batch:
                            selected_inputs.add(request.fingerprint)
                        self.state.enqueue(request, force=True)
                        seeds_seen += 1
                        tracker.set_item_progress(seeds_seen, max(seeds_seen, 1))
                    if required_batch:
                        self.state.save_checkpoint(run_id, "plugin_batch_inputs", "selection",
                                                   batch_input_manifest(selected_inputs))
                    if seeds_seen:
                        tracker.set_item_progress(seeds_seen, seeds_seen)
            tracker.end_stage("ingest")
            execution_plan = self._execution_plan(max_pages=limit, max_requests=max_requests)
            self._active_plan_hash = str(execution_plan.get("plan_hash", "") or "")
            self._marked_plan_nodes = set()
            self.state.save_checkpoint(
                run_id,
                "setup",
                "setup",
                {
                    "resume": resume, "retry_failed": retry_failed,
                    **({"page_commit": 1} if commit_pages else {}),
                    "revisit_completed": reset_all or reset_api_pagination,
                    "comparison_scope": _comparison_scope(self.config),
                    "config_sha256": self._diagnostic_config_digest(),
                    "config_identity_sha256": config_identity_digest(self.config),
                    "control_generation": control["generation"],
                    **self._cursor_method_binding(),
                    "execution_plan": execution_plan,
                    "semantic_settings": self.config.section("updates"),
                },
            )
            self.metrics.record_stage("setup", time.monotonic() - setup_started)
        except Exception as exc:
            tracker.fail(f"setup failed: {exc}")
            self.state.add_error(run_id, None, "setup", exc, retryable=False)
            self.diagnostics.failure(run_id, "setup", exc)
            self._emit("on_error", run_id=run_id, stage="setup", error=exc, request=None)
            summary = {"run_id": run_id, "status": "failed", "processed": 0, "error": str(exc), **self.state.stats(run_id)}
            self._write_pipeline_summary(summary)
            self.state.finish_run(run_id, "failed", summary)
            raise

        concurrency = effective_concurrency(self.config, int(crawl.get("concurrency", 4)))
        # ★ 2026-11-29：``tuning.live_*`` 三个键此前**零读取点**（``live_concurrency``
        #   里是硬编码的 16 / 200 / 1000），改配置不会有任何效果。
        #   映射收进 ``admission_from_tuning`` —— 这样「配置 → 构造」这一步
        #   可以被直接单测，而不必真跑一次 pipeline（第一版把映射写在这里，
        #   守卫就测不到它）。
        admission = admission_from_tuning(self.config, concurrency)
        pressure_checked: float | None = None
        tree_limit = int(self.config.section("resources").get("maximum_process_tree_bytes", 0))
        strategy = str(crawl.get("strategy", "bfs"))
        rotation = crawl.get("priority_pagination", {})
        pagination = (PaginationTurns(rotation["after"], prefer_next=rotation.get("prefer_next") is True)
                      if strategy == "priority" and rotation else None)
        maximum_depth = int(crawl.get("max_depth", 3))
        attempts = int(self.config.section("http").get("retries", 3))
        # A-P2-1：退出路径 drain 总超时（默认 30s）；超时后取消在途 future 并安全收尾。
        drain_timeout = max(1.0, float(crawl.get("drain_timeout_seconds", 30)))
        processed = 0
        attempted = 0
        by_role: Counter[str] = Counter()
        started_monotonic = time.monotonic()
        status = "succeeded"
        cutoff: DeliveryCutoff | None = None
        pdf_summary: dict[str, Any] | None = None
        inflight: dict[Future[FetchResult], CrawlRequest] = {}
        # A-P3-4：域名在途占用增量表——提交 +1、完成 -1，替代旧实现每次容量查询
        # 全量扫描 inflight 的 O(n) 口径；容量查询 O(1)。
        domain_active: dict[str, int] = {}

        def domain_capacity(url: str) -> int:
            scope = _resolve_scope(url)
            return max(0, admission.domain_limit(scope) - domain_active.get(scope, 0))

        frontier_exhausted = False
        delivery_stop_reason: str | None = None
        # 出网是否被我们**主动**关停（取消/中断）。用于区分「这个 URL 被策略拒绝」与
        # 「我们正在停，请求没机会发出去」——后者不能记成终态 blocked，否则 resume 不再重试，
        # 用户会静默丢掉一部分待抓页面。

        tracker.begin_stage("fetch", expected_items=max(1, limit))
        extract_expected_items = max(1, limit)
        extract_processed = 0

        def plain_crawl() -> bool:
            source, http = self.config.section("source"), self.config.section("http")
            topic = self.config.section("selection").get("topic")
            extract = self.config.section("extract")
            return (not self.config.trial and self.config.source_kind == "crawl" and strategy == "priority"
                    and bool(crawl.get("priority_detail_paths")) and not crawl.get("allow_write_patterns")
                    and self.robots.enabled and self.robots.fail_closed and self._auth_provider is None
                    and not http.get("headers") and not http.get("proxy") and http.get("verify_tls") is True
                    and http.get("dns_fail_closed") is True and crawl.get("same_host") is True
                    and not self.config.section("session").get("persist_cookies")
                    and not self.config.section("updates").get("enabled")
                    and not any(source.get(key) for key in ("login", "auth_check", "headers", "payload",
                                                           "pagination", "seed_template_overrides"))
                    and all(isinstance(seed, str) and "@" not in seed for seed in source.get("seeds", []))
                    and extract.get("mode") == "html" and bool(extract.get("item_selector"))
                    and isinstance(topic, dict) and not topic.get("enabled"))

        feedback_enabled = (crawl.get("priority_feedback") is True and not (resume or retry_failed or retry_batch_from)
                            and plain_crawl())
        maximum_batches = crawl.get("priority_feedback_max_batches")
        turns = (FeedbackRotation(maximum_batches) if feedback_enabled and type(maximum_batches) is int
                 and 1 <= maximum_batches <= 1000 else None)
        seen_keys: set[bytes] = set()
        hints: dict[str, tuple[str, str]] = {}
        overlap_mode = (
            crawl.get("overlap_processing") is True
            and pagination is None and turns is None and not commit_pages
            and not required_batch and not native_alias
        )
        ready: deque[tuple[Future[FetchResult], CrawlRequest]] = deque()
        overlap_ready_byte_limit = int(crawl.get("overlap_ready_bytes", 32 * 1024 * 1024))
        ready_bytes = 0

        def eligible_hints() -> list[tuple[str, str]]:
            # A pause, queue delay or a concurrent refresh can invalidate the initial verdict.
            allowed = [(key, url) for key, (parent, url) in hints.items()
                       if self.robots.cached_explicitly_allows(parent) and self.robots.cached_explicitly_allows(url)]
            return turns.offer(allowed) if turns is not None else allowed

        completion_error: Exception | None = None

        def release_domain_slot(request: CrawlRequest) -> None:
            scope = _resolve_scope(request.url)
            remaining = domain_active.get(scope, 0) - 1
            if remaining <= 0:
                domain_active.pop(scope, None)
            else:
                domain_active[scope] = remaining

        # Fetch slots and the completed-result buffer are each bounded by
        # admission.current; total outstanding results are therefore at most
        # 2 x admission.current and their buffered body bytes are additionally
        # bounded by overlap_ready_bytes. This is intentional prefetch room.
        self._overlap_ready_peak = 0
        self._overlap_ready_bytes_peak = 0
        self._overlap_backpressure_seconds = 0.0
        self._overlap_backpressure_events = 0
        backpressure_started: float | None = None
        scheduling_stats: dict[str, Any] = {
            "samples": 0, "pending_tasks": 0, "pending_bytes": 0,
            "pending_metadata_bytes": 0, "pending_body_bytes": 0, "in_progress_tasks": 0,
            "ready_tasks": 0, "ready_bytes": 0, "inflight_tasks": 0, "oldest_pending_seconds": None,
            "max_pending_tasks": 0, "max_pending_bytes": 0, "max_ready_tasks": 0, "max_ready_bytes": 0,
            "max_inflight_tasks": 0, "max_oldest_pending_seconds": 0.0, "max_task_seconds": 0.0,
            "max_no_progress_seconds": 0.0, "_last_sample_monotonic": None,
            "_last_progress_monotonic": started_monotonic,
        }
        inflight_started: dict[Future[FetchResult], float] = {}

        def sample_queue(now_mono: float, *, force: bool = False) -> None:
            previous = scheduling_stats["_last_sample_monotonic"]
            if not force and previous is not None and now_mono - previous < 0.25:
                return
            scheduling_stats["_last_sample_monotonic"] = now_mono
            snapshot = self.state.queue_metrics()
            scheduling_stats["samples"] += 1
            for key in ("pending_tasks", "pending_bytes", "pending_metadata_bytes",
                        "pending_body_bytes", "in_progress_tasks", "oldest_pending_seconds"):
                scheduling_stats[key] = snapshot[key]
            scheduling_stats["ready_tasks"] = len(ready)
            scheduling_stats["ready_bytes"] = ready_bytes
            scheduling_stats["inflight_tasks"] = len(inflight)
            scheduling_stats["max_pending_tasks"] = max(scheduling_stats["max_pending_tasks"], snapshot["pending_tasks"])
            scheduling_stats["max_pending_bytes"] = max(scheduling_stats["max_pending_bytes"], snapshot["pending_bytes"])
            scheduling_stats["max_ready_tasks"] = max(scheduling_stats["max_ready_tasks"], len(ready))
            scheduling_stats["max_ready_bytes"] = max(scheduling_stats["max_ready_bytes"], ready_bytes)
            scheduling_stats["max_inflight_tasks"] = max(scheduling_stats["max_inflight_tasks"], len(inflight))
            oldest = snapshot["oldest_pending_seconds"]
            if oldest is not None:
                scheduling_stats["max_oldest_pending_seconds"] = max(
                    scheduling_stats["max_oldest_pending_seconds"], oldest)
            scheduling_stats["max_no_progress_seconds"] = max(
                scheduling_stats["max_no_progress_seconds"],
                now_mono - scheduling_stats["_last_progress_monotonic"],
            )

        def pending_result_bytes(future: Future[FetchResult]) -> int:
            try:
                body = getattr(future.result(), "body", b"")
                return len(body) if isinstance(body, (bytes, bytearray, str)) else 0
            except Exception:
                return 0

        def promote_done() -> None:
            nonlocal ready_bytes
            if not overlap_mode:
                return
            for future in list(inflight):
                if future.done():
                    request = inflight.pop(future)
                    release_domain_slot(request)
                    ready.append((future, request))
                    ready_bytes += pending_result_bytes(future)
            self._overlap_ready_peak = max(self._overlap_ready_peak, len(ready))
            self._overlap_ready_bytes_peak = max(self._overlap_ready_bytes_peak, ready_bytes)

        def observe_learning(request: CrawlRequest, result: FetchResult) -> None:
            """Update run-local ranking after an accepted page outcome, then re-score pending links.

            Only pre-visit URL/anchor features are used for candidates. Newly accepted
            business-unique entities are the label. The bounded pending refresh keeps decision cost
            linear in a fixed window instead of scanning an unbounded frontier per page.
            """
            learning = getattr(self, "priority_learning", None)
            if (learning is None or not isinstance(request.meta, dict)
                    or "_learning_base" not in request.meta or request.kind != "page"):
                return
            reward = result.meta.get("_accepted_new_entities")
            if reward is None:
                reward = result.meta.get("_accepted_new_records", 0)
            if type(reward) is not int or reward < 0:
                reward = 0
            observe_started = time.monotonic()
            anchor = str(request.meta.get("anchor") or "")
            features = learning.features(request.url, anchor, request.depth)
            try:
                base = float(request.meta.get("_learning_base") or 0.0)
            except (TypeError, ValueError):
                base = 0.0
            learning.observe(features, reward, predicted=round(float(request.priority) - base, 6))
            learning.observe_seconds += max(0.0, time.monotonic() - observe_started)
            rescore_started = time.monotonic()
            rows = self.state.rows(
                "SELECT id,url,depth,meta_json,priority FROM frontier "
                "WHERE status='pending' AND kind='page' AND json_extract(meta_json,'$._learning_base') IS NOT NULL "
                "ORDER BY id LIMIT 4096"
            )
            changes: list[tuple[int, float]] = []
            for row in rows:
                try:
                    meta = json.loads(row["meta_json"] or "{}")
                    row_base = float(meta.get("_learning_base") or 0.0)
                    scored = round(row_base + learning.predict(
                        learning.features(row["url"], str(meta.get("anchor") or ""), int(row["depth"])),
                    ), 6)
                    if abs(scored - float(row["priority"])) > 1e-6:
                        changes.append((int(row["id"]), scored))
                except (TypeError, ValueError, json.JSONDecodeError):
                    continue
            learning.rescores += 1
            learning.rescore_rows += len(rows)
            if len(rows) >= 4096:
                learning.rescore_at_cap += 1
            if changes:
                learning.rewrites += self.state.update_pending_priorities(changes)
            learning.rescore_seconds += max(0.0, time.monotonic() - rescore_started)

        def consume(future: Future[FetchResult], *, draining: bool, request_hint: CrawlRequest | None = None,
                    slot_released: bool = False) -> None:
            nonlocal processed, frontier_exhausted, extract_processed, status, callback, completion_error
            nonlocal delivery_stop_reason
            request = inflight.pop(future, None)
            if request is None:
                request = request_hint
            if request is None:
                return
            started = inflight_started.pop(future, None)
            if started is not None:
                scheduling_stats["max_task_seconds"] = max(
                    scheduling_stats["max_task_seconds"], time.monotonic() - started)
            if not slot_released:
                release_domain_slot(request)
            publishing = False
            try:
                result = future.result()
                self._mark_plan_node(run_id, "fetch")
                admission.observe(result.elapsed_seconds, domain=_resolve_scope(request.url),
                                  failed=result.status >= 400, rate_limited=result.status == 429)
                consume_started = time.monotonic()
                candidates: dict[str, str] = {}
                page = PageCommit(self.state, run_id, request) if commit_pages else None
                if page is not None:
                    self._handle_result(run_id, result, maximum_depth, page=page)
                elif feedback_enabled:
                    self._handle_result(run_id, result, maximum_depth, feedback=candidates, seen_keys=seen_keys)
                else:
                    self._handle_result(run_id, result, maximum_depth)
                accepted_new = result.meta.get("_accepted_new_records")
                if type(accepted_new) is int:
                    admission.observe_outcome(
                        accepted_new, max(0.001, time.monotonic() - consume_started),
                        task_kind=str(getattr(request, "kind", "unknown") or "unknown"),
                    )
                self.metrics.record_stage("result_processing", time.monotonic() - consume_started)
                frontier_exhausted = False
                # 已成功处理重定向响应后，把精确最终 URL 记为同一请求的已完成别名。
                # _handle_result 可能已从页面发现该 URL 并入队，因此这里同时收敛
                # 新插入的 pending 项；不做 apex/www 全局折叠，不改变安全范围语义。
                if page is not None:
                    # A failed acknowledgement must not export working rows. A
                    # later client callback must not reopen a committed parent.
                    publishing = True
                    try:
                        page.confirm(result.final_url, result.status)
                    except Exception as exc:
                        raise RuntimeError("page acknowledgement failed") from exc
                else:
                    self.state.mark_redirect_target_done(request, result.final_url)
                    changed = self.state.mark_done(request.fingerprint)
                    # The frontier write has returned. A missing acknowledgement
                    # or a later observer failure is not a new network attempt.
                    publishing = True
                    try:
                        if changed != 1:
                            raise RuntimeError("missing frontier completion")
                        self.state.save_checkpoint(
                            run_id, "fetch", request.fingerprint, {"url": result.final_url, "status": result.status},
                        )
                    except Exception as problem:
                        if draining:
                            LOGGER.warning("收尾时无法确认抓取检查点；不重新认领该请求")
                            return
                        completion_error = problem
                    if not draining and completion_error is not None:
                        # Outside the except block: a sibling's diagnostic must
                        # never inherit these details through exception context.
                        raise RuntimeError("抓取完成确认失败，未发布本轮交付")
                if live is not None and not draining:
                    live.submit(self.state, run_id)
                observe_learning(request, result)
                if candidates:
                    for key, url in candidates.items():
                        if len(hints) >= 32:
                            break
                        hints[key] = result.final_url, url
                processed += 1
                extract_processed += 1
                progress_now = time.monotonic()
                scheduling_stats["max_no_progress_seconds"] = max(
                    scheduling_stats["max_no_progress_seconds"],
                    progress_now - scheduling_stats["_last_progress_monotonic"],
                )
                scheduling_stats["_last_progress_monotonic"] = progress_now
                LOGGER.info("[%s/%s] %s %s", processed, limit, result.status, result.final_url)
                tracker.set_item_progress(processed, limit)
                if tracker._current_stage != "extract":
                    tracker.begin_stage("extract", expected_items=extract_expected_items)
                tracker.set_item_progress(extract_processed, extract_expected_items)
                if callback:
                    elapsed = max(0.001, time.monotonic() - started_monotonic)
                    rate = processed / elapsed
                    try:
                        callback(
                            "crawl_progress",
                            {
                                "processed": processed,
                                "limit": limit,
                                "url": result.final_url,
                                "pages_per_second": round(rate, 3),
                                "eta_seconds": round((limit - processed) / rate, 1) if rate else None,
                            },
                        )
                    except Exception as problem:
                        # Do not call a broken progress observer again while
                        # draining already-admitted siblings. Keep the first error.
                        callback = None
                        if draining:
                            LOGGER.warning("收尾时进度回调失败；继续回收本批请求")
                            return
                        completion_error = problem
                    if not draining and completion_error is not None:
                        raise RuntimeError("抓取确认后进度回调失败，未发布本轮交付")
            except AliasRejectedError:
                self.state.mark_done(request.fingerprint, status="failed", error="builtin alias input rejected")
                raise
            except CancelledError:
                if publishing:
                    raise
                # A-P2-1：drain 总超时取消的在途任务退回 pending，不记失败、不污染终态聚合。
                self.state.mark_done(request.fingerprint, status="pending")
                LOGGER.info("在途任务被收尾超时取消，退回待处理: %s", request.url)
                return
            except BrowserNavigationIncompleteError as exc:
                if publishing:
                    raise
                delivery_stop_reason = delivery_stop_reason or exc.code
                self.state.mark_done(request.fingerprint, status="pending", error=str(exc))
                self.state.add_error(run_id, request, "fetch", exc, retryable=False)
                self.diagnostics.failure(run_id, "fetch", exc, request=request)
                LOGGER.warning("页面未完成加载，保留待处理状态: %s", request.url)
                self.metrics.increment("omnicrawler_failures_total", stage="fetch", error=type(exc).__name__)
                self._emit("on_error", run_id=run_id, stage="fetch", error=exc, request=request)
            except (PermissionError, PolicyBlockedError) as exc:
                if publishing:
                    raise
                if isinstance(exc, TaskStoppedError) and self.run_control.read().get("stop_requested"):
                    # 出网是被我们自己关的，不是这个 URL 被策略拒绝。
                    # 退回 pending（可重试），而不是 blocked（终态、resume 不会重试）——
                    # 宁可下次运行再判一次，也不要静默丢失这部分 URL。
                    status = "cancelled"
                    self.state.mark_done(request.fingerprint, status="pending")
                    LOGGER.info("出网已按请求停用，%s 退回待处理", request.url)
                    return
                if isinstance(exc, TaskQuotaExhaustedError):
                    delivery_stop_reason = delivery_stop_reason or "egress_limit"
                    self.state.mark_done(request.fingerprint, status="pending", error=str(exc))
                else:
                    self.state.mark_done(request.fingerprint, status="blocked", error=str(exc))
                self.state.add_error(run_id, request, "policy", exc, retryable=False)
                self.diagnostics.failure(run_id, "policy", exc, request=request)
                LOGGER.warning("已拦截 %s: %s", request.url, exc)
                self.metrics.increment("omnicrawler_failures_total", stage="policy", error=type(exc).__name__)
                self._emit("on_error", run_id=run_id, stage="policy", error=exc, request=request)
            except ExtractionError as exc:
                if publishing:
                    raise
                if isinstance(exc, CollectionContractMismatchError):
                    delivery_stop_reason = delivery_stop_reason or exc.code
                self.state.add_error(run_id, request, "extract", exc, retryable=False)
                self.state.mark_done(request.fingerprint, status="failed", error=str(exc))
                self.diagnostics.failure(run_id, "extract", exc, request=request)
                LOGGER.error("提取失败 %s: %s: %s", request.url, type(exc).__name__, exc)
                self.metrics.increment("omnicrawler_failures_total", stage="extract", error=type(exc).__name__)
                self._emit("on_error", run_id=run_id, stage="extract", error=exc, request=request)
            except Exception as exc:  # Per-URL isolation and retry boundary.
                if publishing:
                    raise
                response = getattr(exc, "response", None)
                admission.observe(0, domain=_resolve_scope(request.url), failed=True,
                                  rate_limited=getattr(exc, "http_status", getattr(response, "status_code", None)) == 429)
                info = describe_error(exc)
                self.state.add_error(run_id, request, "fetch", exc, retryable=info.retryable)
                self.state.mark_failed(request, exc, attempts, retryable=info.retryable)
                self.diagnostics.failure(run_id, "fetch", exc, request=request)
                LOGGER.error("抓取失败 %s: %s: %s", request.url, type(exc).__name__, exc)
                self.metrics.increment("omnicrawler_failures_total", stage="fetch", error=type(exc).__name__)
                self._emit("on_error", run_id=run_id, stage="fetch", error=exc, request=request)

        def consume_ready(timeout: float, *, draining: bool = False) -> set[Future[FetchResult]]:
            done, pending = wait(inflight, timeout=timeout,
                                 return_when=ALL_COMPLETED if draining else FIRST_COMPLETED)
            # Keep exactly this wait snapshot's iteration order, not seed order.
            # Drop each consumed future before its sibling and before the next claim.
            ready = deque(done)
            del done
            while ready:
                consume(ready.popleft(), draining=draining)
            return pending

        def drain(timeout: float) -> None:
            """Consume results within the grace period; never join a running fetch here."""
            nonlocal ready_bytes
            if overlap_mode:
                promote_done()
                while ready:
                    future, request = ready.popleft()
                    ready_bytes -= pending_result_bytes(future)
                    consume(future, draining=True, request_hint=request, slot_released=True)
            if not inflight:
                return
            remaining = consume_ready(timeout, draining=True)
            if not remaining:
                return
            still_running = 0
            for future in remaining:
                # cancel() cannot stop a running Python thread. Remove ownership
                # of its result on the coordinator, *without* calling result().
                if not future.cancel():
                    still_running += 1
                    self._drain_retired = True
                request = inflight.pop(future)
                self.state.mark_done(request.fingerprint, status="pending")
            if still_running:
                self.egress.disconnect_task()
            self.state.save_checkpoint(run_id, "drain", "deadline", {
                "requeued": len(remaining), "retired_fetches": still_running,
                "workspace_lease_held_until_worker_exit": bool(still_running),
            })
            LOGGER.warning("收尾达到 %.1fs：退回 %d 个请求；%d 个未退出的读取保留原工作区租约",
                           timeout, len(remaining), still_running)

        resource_limited = False

        def record_limit(exc: ResourceLimitError) -> None:
            nonlocal status, resource_limited
            status = "failed"
            resource_limited = True
            tracker.fail(f"resource exceeded: {exc}")
            self.state.add_error(run_id, None, "resources", exc, retryable=True)
            self.diagnostics.failure(run_id, "resources", exc)
            self.metrics.increment("omnicrawler_failures_total", stage="resources", error=type(exc).__name__)
            self._emit("on_error", run_id=run_id, stage="resources", error=exc, request=None)

        def safe_drain() -> None:
            """三路退出路径复用的安全收尾：带超时 drain，异常隔离不阻断终态落库。"""
            try:
                drain(timeout=drain_timeout)
            except Exception:  # noqa: BLE001 —— 收尾阶段再抛错不得掩盖原始异常 / 终态
                LOGGER.warning("收尾 drain 阶段出现异常（已隔离，继续落终态）", exc_info=True)

        from ..quality.delivery_privacy import delivery_privacy
        from .live_export import LiveExport

        live: LiveExport | None = None
        try:
            executor = self._get_executor(max(1, concurrency))
            if crawl.get("overlap_export") is True:
                if not overlap_mode:
                    raise ValueError("并行导出需要普通并行处理流程")
                def export_stopped() -> bool:
                    return bool(self.run_control.read().get("stop_requested") or (should_stop and should_stop()))

                from .exporters import _project_delivery_record

                live = LiveExport(delivery_privacy(self.config), overlap_ready_byte_limit,
                                  export_stopped, _project_delivery_record)

            def control_notify(event: str, details: dict[str, Any]) -> None:
                if event == "paused":
                    self.state.transition_run(run_id, "paused", reason="user_pause")
                    pause_id = details.get("pause_request_id")
                    if (not inflight and not required_batch and not self._drain_retired
                            and isinstance(pause_id, str) and details.get("generation") == control["generation"]):
                        self.state.save_checkpoint(run_id, "scheduler_pause", "coordinator", {
                            "pause_request_id": pause_id,
                            "control_generation": control["generation"],
                            "scope": "ordinary_coordinator",
                        })
                    tracker.pause()
                elif event == "resumed":
                    self.state.transition_run(run_id, "running", reason="user_resume")
                    tracker.resume()
                if callback:
                    callback(event, details)

            while inflight or ready or (not frontier_exhausted and processed < limit):

                if not self.run_control.wait_if_paused(notify=control_notify):
                    status = "cancelled"
                    self.egress.disconnect_task()
                    safe_drain()
                    break
                if (live is not None and live.cancelled) or (should_stop and should_stop()):
                    status = "cancelled"
                    self.run_control.request_stop()
                    self.egress.disconnect_task()
                    safe_drain()
                    break
                try:
                    resource_snapshot = self.resource_guard.check()
                except ResourceLimitError as exc:
                    record_limit(exc)
                    safe_drain()
                    break
                if resource_snapshot.get("disk_free_bytes") is not None:
                    self.metrics.gauge(
                        "omnicrawler_disk_free_bytes", float(resource_snapshot["disk_free_bytes"])
                    )

                now = time.monotonic()
                if admission.enabled and (pressure_checked is None or now - pressure_checked >= MACHINE_SAMPLE_SECONDS):
                    pressure_checked = now
                    admission.observe_machine_pressure(local_resource_pressure(tree_limit), sampled_at=now)
                    admission.observe_user_priority(local_user_priority_signals(now=now))
                self.metrics.gauge("omnicrawler_admission_concurrency", float(admission.current))
                if overlap_mode:
                    promote_done()
                    # Producer backpressure: work remains, but the bounded
                    # ready/outstanding window prevents another claim.
                    pending_work = (
                        not frontier_exhausted and delivery_stop_reason is None
                        and processed + len(inflight) + len(ready) < limit
                        and attempted < max_requests
                        and self.state.pending_count() > 0
                    )
                    blocked = pending_work and (
                        len(inflight) + len(ready) >= 2 * admission.current
                        or ready_bytes >= overlap_ready_byte_limit
                    )
                    if blocked:
                        if backpressure_started is None:
                            backpressure_started = time.monotonic()
                            self._overlap_backpressure_events += 1
                    elif backpressure_started is not None:
                        self._overlap_backpressure_seconds += time.monotonic() - backpressure_started
                        backpressure_started = None
                while (
                    not frontier_exhausted
                    and delivery_stop_reason is None
                    and len(inflight) < admission.current
                    and (not overlap_mode or (len(inflight) + len(ready) < 2 * admission.current
                                              and ready_bytes < overlap_ready_byte_limit))
                    and processed + len(inflight) + len(ready) < limit
                    # attempted includes every submitted future, including those still in flight.
                    and attempted < max_requests
                ):
                    want = min(
                        admission.current - len(inflight),
                        limit - processed - len(inflight) - len(ready),
                        max_requests - attempted,
                    )
                    if overlap_mode:
                        want = min(want, 2 * admission.current - len(inflight) - len(ready))
                    if role_reserves:
                        allowed_roles = allowed_submission_roles(
                            role_reserves, dict(by_role), self.state.pending_role_counts(), max_requests)
                        if not allowed_roles:
                            frontier_exhausted = self.state.pending_count() == 0
                            break
                        want = 1
                        batch = self.state.claim(1, strategy, domain_scope=_resolve_scope,
                                                 worker=run_id if commit_pages else None,
                                                 domain_capacity=domain_capacity, pagination=pagination,
                                                 host_stable=True, feedback=eligible_hints if hints else None,
                                                 roles=allowed_roles)
                    else:
                        batch = self.state.claim(want, strategy, domain_scope=_resolve_scope,
                                                 worker=run_id if commit_pages else None,
                                                 domain_capacity=domain_capacity, pagination=pagination,
                                                 host_stable=True, feedback=eligible_hints if hints else None)
                    if turns is not None:
                        turns.observe(batch)
                    claimed_learning = getattr(self, "priority_learning", None)
                    if claimed_learning is not None:
                        claimed_learning.decisions += sum(
                            1 for item in batch if "_learning_base" in item.meta
                        )
                    hints.clear()
                    if not batch:
                        # Domain slots can be occupied while pending work remains.
                        # A temporary admission gap must not end the crawl after
                        # the last in-flight request fails.
                        frontier_exhausted = self.state.pending_count() == 0
                        break
                    for request in batch:
                        if native_alias and not native_alias.accepts_request(request):
                            self.state.mark_done(request.fingerprint, status="pending")
                            raise AliasRejectedError("builtin.copy_missing_alias refused an unselected request")
                        # A worker may change request metadata before submit returns.
                        role = submission_role(request)
                        future = executor.submit(self._fetch_checked, run_id, request)
                        inflight[future] = request
                        inflight_started[future] = time.monotonic()
                        scope = _resolve_scope(request.url)
                        domain_active[scope] = domain_active.get(scope, 0) + 1
                        attempted += 1
                        by_role[role] += 1

                sample_queue(time.monotonic())
                if overlap_mode:
                    if ready:
                        future, request = ready.popleft()
                        ready_bytes -= pending_result_bytes(future)
                        consume(future, draining=False, request_hint=request, slot_released=True)
                        continue
                    if not inflight:
                        break
                    wait_timeout = float(crawl.get("wait_timeout_seconds", 60))
                    wait(inflight, timeout=min(wait_timeout, 0.25), return_when=FIRST_COMPLETED)
                    continue
                if not inflight:
                    break

                wait_timeout = float(crawl.get("wait_timeout_seconds", 60))
                # A long fetch timeout is not the poll interval for a user's stop.
                consume_ready(min(wait_timeout, 0.25))

                self.metrics.gauge(
                    "omnicrawler_frontier_pending", float(self.state.pending_count())
                )
            if backpressure_started is not None:
                self._overlap_backpressure_seconds += time.monotonic() - backpressure_started
                backpressure_started = None
            try:
                tracker.end_stage("fetch")
            except Exception:  # noqa: BLE001
                pass
            try:
                tracker.end_stage("extract")
            except Exception:  # noqa: BLE001
                pass
            # An interrupted loop is not a budget stop. An ordinary loop can
            # still be reported as failed later when every dispatched job failed.
            interrupted = status != "succeeded"
            # === 终态聚合：异常不得伪装成功 ===
            # 逐请求失败被隔离是**正确的健壮性**（一个坏 URL 不该毁掉整轮），
            # 但隔离之后必须把结果反映到终态，否则「全部抓取失败」也会对外报告 succeeded。
            # 判据取自流水线自己写的 errors 记录（与 GUI 文案「任务部分成功(存在错误记录)」同源，
            # 也与 core/run_state.py 的别名 completed_with_errors → partial_success 一致）：
            #   * 有请求被尝试、却一页都没交付 → failed
            #   * 有交付但存在错误记录         → partial_success
            #   * 无尝试（空 frontier，例如增量重跑无事可做）→ 维持 succeeded
            if status == "succeeded":
                error_total = int(self.state.stats(run_id).get("errors", 0) or 0)
                if attempted > 0 and processed == 0:
                    status = "failed"
                    no_delivery = RuntimeError(
                        f"本轮未交付任何页面（已尝试 {attempted} 次，错误记录 {error_total} 条）"
                    )
                    LOGGER.error("%s —— 终态记为 failed", no_delivery)
                    if error_total == 0:
                        # 失败了却没有留下可定位的原因：补一条阶段级错误，
                        # 避免出现「任务失败但查不到为什么」。
                        self.state.add_error(run_id, None, "crawl", no_delivery, retryable=True)
                    self.diagnostics.failure(run_id, "crawl", no_delivery)
                    self.metrics.increment(
                        "omnicrawler_failures_total", stage="crawl", error="NoPageDelivered"
                    )
                    self._emit("on_error", run_id=run_id, stage="crawl", error=no_delivery, request=None)
                elif error_total > 0:
                    status = "partial_success"
                    LOGGER.warning(
                        "本轮已交付 %d 页，但存在 %d 条错误记录 —— 终态记为 partial_success",
                        processed,
                        error_total,
                    )

            browser_limited = self.state.browser_budget_blocked(run_id)
            if browser_limited and status == "succeeded":
                # A usable DOM is positive evidence only. A blocked script or
                # API may account for every row missing from this snapshot.
                status = "partial_success"

            sample_queue(time.monotonic(), force=True)
            scheduling_stats["overlap_ready_tasks_peak"] = self._overlap_ready_peak
            scheduling_stats["overlap_ready_bytes_peak"] = self._overlap_ready_bytes_peak
            scheduling_stats["backpressure_events"] = self._overlap_backpressure_events
            scheduling_stats["backpressure_seconds"] = round(self._overlap_backpressure_seconds, 6)
            scheduling_stats.pop("_last_sample_monotonic", None)
            scheduling_stats.pop("_last_progress_monotonic", None)
            adaptive = {
                "enabled": admission.enabled, "maximum": admission.maximum, "final": admission.current,
                "adjustments": admission.audit, "machine_pressure": admission.machine_pressure,
                "outcomes": {"aware": admission.outcome_aware, "ready": admission.outcome_ready,
                             "buckets": admission.outcome_summary()},
                "user_priority": admission.user_priority,
                "scheduling": scheduling_stats,
            }
            self.state.save_checkpoint(run_id, "adaptive", "admission", adaptive)
            crawl_status = {"processed": processed, "adaptive": adaptive, "effective_max_pages": limit,
                            "submission_budget": {"maximum": max_requests, "submitted": attempted,
                                                  "by_role": dict(by_role), "interrupted": interrupted},
                            "scheduling": scheduling_stats,
                            "page_limit_reached": processed >= limit and status in {"succeeded", "partial_success"},
                            **self.state.stats(run_id)}
            if browser_limited:
                crawl_status["browser_egress_budget_blocked"] = True
            if turns is not None:
                crawl_status["feedback_rotation"] = turns.receipt()
            final_learning = getattr(self, "priority_learning", None)
            if final_learning is not None:
                crawl_status["priority_learning"] = final_learning.receipt()
            self.state.save_checkpoint(run_id, "crawl", "crawl", crawl_status)
            self.metrics.record_stage("crawl", time.monotonic() - started_monotonic)
            if callback:
                callback("crawl", crawl_status)

            if native_alias and status != "cancelled" and (status != "succeeded" or processed != 1
                    or not self.state.stats(run_id).get("records")):
                raise AliasRejectedError("builtin.copy_missing_alias could not complete its local input")

            # A stop can arrive after the scheduler's last poll. Bind the
            # remaining checks to this invocation, not to a workspace-global flag.
            from .exporters import export_all

            outputs = self.config.section("outputs")
            if delivery_stop_reason is not None and status != "cancelled" and not required_batch:
                tracker.fail()
                # A budget/navigation stop must not erase pages that already
                # completed: keep the aggregated partial_success; publish is
                # still held by the egress_limited/publication_hold branch.
                stop_status = "partial_success" if status == "partial_success" else "failed"
                return self._stage_exports(
                    run_id, stop_status, processed, None, callback,
                    egress_limited=delivery_stop_reason == "egress_limit",
                    browser_navigation_incomplete=delivery_stop_reason == "browser_navigation_incomplete",
                    collection_contract_mismatch=delivery_stop_reason == CollectionContractMismatchError.code,
                )
            if (status in {"succeeded", "partial_success"} and not required_batch and not self.config.trial
                    and configured_exporters(outputs) == ["default"]
                    and self.registry.exporters.get("default") is export_all and not self.state.conn.in_transaction
                    and not self.config.section("download").get("verified_pdf_manifest")
                    and not self.config.section("updates").get("notifications", {}).get("include_removed")):
                cutoff = DeliveryCutoff(self.state, run_id, self.run_control, control["generation"], should_stop)
                if cutoff.stopped():
                    status = "cancelled"
                    self.egress.disconnect_task()
            if (status in {"succeeded", "partial_success"} and not self.config.trial and cutoff is None
                    and retain_verified_previous_requested(outputs)):
                raise ValueError("无法为 outputs.retain_verified_previous 启用内置交付确认，未发布")

            # A final page can fill the workspace without another admission
            # poll. Check an enabled quota before starting any new output.
            if not required_batch and not self.config.trial:
                if status in {"succeeded", "partial_success"} and self.resource_guard.maximum_workspace_bytes:
                    try:
                        self.resource_guard.check(force=True)
                    except ResourceLimitError as exc:
                        record_limit(exc)
                if resource_limited:
                    return self._stage_exports(run_id, status, processed, None, callback, resource_limited=True)

            # === Stage: PDF ===
            # 阶段定义（启用判据、指标、检查点）在 pipeline_ops.pdf_stage；这里只调用。
            pdf_summary = run_pdf_stage(
                self.config,
                self.state,
                run_id=run_id,
                run_pdf=run_pdf,
                status=status,
                callback=callback,
                should_stop=should_stop,
                metrics=self.metrics,
            )

            status = after_pdf_stage(status, pdf_summary)
            if (status != "cancelled" and pdf_summary is not None
                    and self.config.section("processors").get("pdf", {}).get("main_records", "none") != "none"):
                from ..pipeline_ops.pdf_records import projection_issue_message, promote_pdf_records
                from ..plugins.plugin_runtime import transform_record

                def transform_pdf(record):
                    for transformer in self._transformers:
                        record = transform_record(transformer, record)
                    return record

                report = promote_pdf_records(
                    self.config, self.state, run_id, pdf_summary, transform_pdf,
                    lambda request, records: accept_main_records(
                        self, run_id, request, records, processor="document-workbench",
                        deduplicate_by=("pdf_record_key",),
                        mirror_projected=self.config.section("storage")["records"].get("include_pdf_projections") is True,
                    ),
                )
                pdf_summary["main_records"] = report
                self.state.save_checkpoint(run_id, "pdf", "pdf", pdf_summary)
                if report["status"] in {"failed", "partial"}:
                    pdf_issue = ValueError(projection_issue_message(report))
                    self.state.add_error(run_id, None, "pdf_records", pdf_issue, retryable=False)
                    if report["status"] == "failed" and not self.state.stats(run_id).get("records", 0):
                        raise pdf_issue  # No new main record: preserve previous good exports.
                    if status == "succeeded":
                        status = "partial_success"

            if live is not None:
                live.finish(discard=status == "cancelled" or live.cancelled)
                if live.cancelled:
                    status = "cancelled"
            # === Stage: Export ===
            tracker.begin_stage("export")
            if cutoff and status in {"succeeded", "partial_success"} and cutoff.stopped():
                status = "cancelled"
                self.egress.disconnect_task()
            if (cutoff is not None and native_local and pdf_summary is None and self.resource_guard.maximum_workspace_bytes
                    and outputs.get("csv") is True and outputs.get("jsonl") is True and outputs.get("xlsx") is False
                    and not any(outputs.get(name) for name in ("parquet", "duckdb", "ai_act_summary", "page_markdown"))):
                cutoff.workspace_bytes_admission = self.resource_guard.check_workspace_bytes
            with cutoff.active() if cutoff and status in {"succeeded", "partial_success"} else nullcontext():
                try:
                    with live.replay() if live is not None and status != "cancelled" else nullcontext():
                        exported = self._stage_exports(run_id, status, processed, pdf_summary, callback)
                    if status in {"succeeded", "partial_success"}:
                        self._mark_plan_node(run_id, "deliver")
                except DeliveryWorkspaceLimitError as limit:
                    if limit.cutoff is not cutoff or self._failed_delivery is not None:
                        raise
                    record_limit(limit)
                    return self._stage_exports(
                        run_id, status, processed, None, callback, resource_limited=True, workspace_admission_failed=True,
                    )
            if exported.get("status") == "cancelled":
                status = "cancelled"
            tracker.end_stage("export")
            if status == "cancelled":
                tracker.cancel()
            elif status == "failed":
                tracker.fail()
            else:
                tracker.finish()
            return exported
        except KeyboardInterrupt as interrupted:
            if cutoff is not None and cutoff.confirmed is not None:
                self.egress.disconnect_task()
                try:
                    self._record_interrupted_delivery(cutoff, processed, tracker)
                except (OSError, sqlite3.Error) as error:
                    interrupted.add_note(f"无法确认中断时的交付记录：{type(error).__name__}")
                raise
            status = "cancelled"
            self.run_control.request_stop()
            self.egress.disconnect_task()
            # 收尾必须**在任何中断下都完成**：否则 run 会永远停在 running，
            # 运维侧看到的是「还在跑」——一个会误导人的状态。
            # 二次 Ctrl-C 是常见操作，而 drain 会把在途请求的异常一并抛出，
            # 因此这里用 try/finally 保证终态落库，而不吞掉异常。
            try:
                safe_drain()
            finally:
                summary = {"run_id": run_id, "status": status, "processed": processed, **self.state.stats(run_id)}
                self._write_pipeline_summary(summary)
                self.state.finish_run(run_id, status, summary)
                tracker.cancel()
            raise
        except Exception as exc:
            status = "failed"
            # Persist only a host-owned message; re-raise the original object below.
            reported = RuntimeError(str(exc)) if completion_error is not None else exc
            self.egress.disconnect_task()
            try:
                safe_drain()
            finally:
                # 同上：错误收尾期间若再收到中断，终态仍须落库。
                tracker.fail(f"pipeline failed: {reported}")
                self.state.add_error(run_id, None, "pipeline", reported, retryable=False)
                self.diagnostics.failure(run_id, "pipeline", reported)
                self._emit("on_error", run_id=run_id, stage="pipeline", error=reported, request=None)
                summary = {"run_id": run_id, "status": status, "processed": processed, "error": str(reported), **self.state.stats(run_id)}
                if pdf_summary is not None and "main_records" in pdf_summary:
                    # Persist just the host-generated counts/reason codes, not plugin output or file paths.
                    summary["pdf"] = {"main_records": pdf_summary["main_records"]}
                if self._failed_delivery is not None and self._failed_delivery[0] == run_id:
                    summary["export"] = self._failed_delivery[1]
                if not isinstance(exc, AliasRejectedError):
                    self._write_pipeline_summary(summary)
                self.state.finish_run(run_id, status, summary)
            if completion_error is None:
                raise
        finally:
            try:
                safe_drain()
            finally:
                if live is not None:
                    live.close()
                    self._overlap_export_stats = {
                        "peak_bytes": live.peak, "reused": live.hits, "oversized": live.skipped,
                        "saturated": live.saturated, "wait_seconds": live.wait_seconds,
                        "wait_events": live.wait_events, "spill_peak_bytes": live.spill_peak,
                    }
        # Only the initiating caller receives the original object and cause.
        raise completion_error

    def _rebuild_quality_stats(self, run_id: str) -> None:
        """Recompute quality_stats from the remaining records after a scoped reset."""
        from ..quality import assess_records

        extract = self.config.section("extract")
        records: list[Any] = []
        for row in self.state.rows(
            "SELECT source_url, record_type, data_json, evidence_json FROM records WHERE run_id=?",
            (run_id,),
        ):
            try:
                data = json.loads(row["data_json"])
                evidence = json.loads(row["evidence_json"])
            except (TypeError, ValueError):
                continue
            if isinstance(data, dict) and isinstance(evidence, dict):
                records.append(ExtractedRecord(row["source_url"], row["record_type"], data, evidence))
        summary = assess_records(
            records, extract.get("fields", {}) or {},
            float(extract.get("quality_threshold", 0.8)),
            [],  # unique_by is not a declared extract config key (validation rejects it).
            review_policy=str(extract.get("review_policy", "recall")),
            review_low_confidence=bool(extract.get("review_low_confidence", True)),
        )
        with self.state._lock, self.state.conn:
            self.state.conn.execute("DELETE FROM quality_stats WHERE run_id=?", (run_id,))
        self.state.add_quality_stats(run_id, summary["field_stats"])

    def _refresh_scoped_occurrences(self, run_id: str, archive_rows: list[dict[str, Any]]) -> None:
        """Rebuild local response-occurrence receipts for records re-extracted in place.

        Scoped re-extraction assigns new record ids (derived from the new values).
        Without refreshing the receipts, the old ids would leave the dependency
        report unverified even though the same host-owned archive was read.
        """
        from ..core.collection_contract import collection_reference
        from ..core.utils import json_text
        from .response_occurrence import STAGE, LocalOccurrence, build_receipt, restore_record_data

        extract_sec = self.config.section("extract")
        fields = extract_sec.get("fields", {}) or {}
        dedup = tuple(str(item) for item in extract_sec.get("deduplicate_by", []))
        rule_sha = hashlib.sha256(json_text(extract_sec).encode()).hexdigest()
        item_path = collection_reference(extract_sec) or str(extract_sec.get("item_path", "$"))
        for row in archive_rows:
            fingerprint = str(row["request_fingerprint"])
            record_rows = self.state.rows(
                "SELECT record_id, source_url, record_type, data_json, evidence_json FROM records "
                "WHERE run_id=? AND request_fingerprint=?", (run_id, fingerprint))
            records = []
            for item in record_rows:
                data, _edited = restore_record_data(self.state.conn, item["record_id"], json.loads(item["data_json"]))
                records.append(ExtractedRecord(item["source_url"], item["record_type"],
                                                data, json.loads(item["evidence_json"])))
            if not records:
                continue
            responses = self.state.rows(
                "SELECT id FROM responses WHERE run_id=? AND request_fingerprint=? "
                "AND content_sha256=? AND status_code<>304 ORDER BY id DESC LIMIT 1",
                (run_id, fingerprint, row["content_sha256"]))
            if not responses:
                continue
            response_id = int(responses[0]["id"])
            body = Path(row["raw_path"]).read_bytes()
            request = CrawlRequest(str(row["url"]), meta={"_fingerprint_override": fingerprint})
            result = FetchResult(request, str(row["final_url"]), int(row["status_code"]),
                                 {"content-type": str(row.get("content_type") or "")},
                                 body, float(row.get("elapsed_seconds") or 0))
            result.meta["local_import"] = True
            contract = LocalOccurrence(response_id, result, item_path, tuple(str(name) for name in fields), rule_sha)
            status, payload = build_receipt(self.state, self.workspace, run_id, request, records,
                                            contract, dedup, None)
            self.state.save_checkpoint(run_id, STAGE, str(response_id), payload, status=status)

    def _refresh_scoped_projected_occurrences(self, run_id: str, archive_rows: list[dict[str, Any]]) -> None:
        """Refresh only the affected plugin-batch group's producer-input receipt."""
        from ..core.models import ProjectedRecordRequest
        from ..core.plugin_record_batch import IDENTITY_FIELD
        from .response_occurrence import STAGE, LocalOccurrence, build_receipt, restore_record_data

        for row in archive_rows:
            fingerprint = str(row["request_fingerprint"])
            receipts = self.state.rows(
                "SELECT idempotency_key,payload_json FROM stage_checkpoints WHERE run_id=? "
                "AND stage='projected_records' AND status='succeeded' "
                "AND json_extract(payload_json,'$.request_fingerprint')=?",
                (run_id, fingerprint),
            )
            if len(receipts) != 1:
                raise RuntimeError("受限投影重放缺少唯一批次回执")
            receipt = receipts[0]
            payload = json.loads(receipt["payload_json"])
            record_ids = payload.get("record_ids") if isinstance(payload, dict) else None
            if not isinstance(record_ids, list) or not record_ids:
                raise RuntimeError("受限投影重放缺少记录清单")
            rows = {r["record_id"]: r for r in self.state.rows(
                "SELECT record_id,source_url,record_type,data_json,evidence_json FROM records "
                "WHERE run_id=? AND request_fingerprint=?", (run_id, fingerprint),
            )}
            records = []
            for record_id in record_ids:
                item = rows.get(record_id)
                if item is None:
                    raise RuntimeError("受限投影重放记录清单不一致")
                data, _edited = restore_record_data(self.state.conn, record_id, json.loads(item["data_json"]))
                records.append(ExtractedRecord(item["source_url"], item["record_type"],
                                               data, json.loads(item["evidence_json"])))
            responses = self.state.rows(
                "SELECT id FROM responses WHERE run_id=? AND request_fingerprint=? "
                "AND content_sha256=? AND status_code<>304 ORDER BY id DESC LIMIT 1",
                (run_id, fingerprint, row["content_sha256"]),
            )
            if not responses:
                continue
            response_id = int(responses[0]["id"])
            body = Path(row["raw_path"]).read_bytes()
            request = ProjectedRecordRequest(
                records[0].source_url, _fingerprint_pin=fingerprint,
                source_key=str(receipt["idempotency_key"]),
                record_keys=tuple(str(record.data.get(IDENTITY_FIELD)) for record in records),
            )
            result_request = CrawlRequest(str(row["url"]), meta={"_fingerprint_override": fingerprint})
            result = FetchResult(result_request, str(row["final_url"]), int(row["status_code"]),
                                  {"content-type": str(row.get("content_type") or "")},
                                  body, float(row.get("elapsed_seconds") or 0))
            result.meta["local_import"] = True
            contract = LocalOccurrence(response_id, result)
            status, receipt_payload = build_receipt(
                self.state, self.workspace, run_id, request, records, contract,
                (IDENTITY_FIELD,), str(payload.get("producer_sha256") or "") or None,
            )
            self.state.save_checkpoint(run_id, STAGE, str(response_id), receipt_payload, status=status)

    def reprocess_records(
        self,
        run_id: str | None = None,
        *,
        callback: Callable[[str, dict[str, Any]], None] | None = None,
        on_progress: Callable[[TaskProgressEvent], None] | None = None,
        record_id: str | None = None,
        only_fingerprints: frozenset[str] | None = None,
    ) -> dict[str, Any]:
        """Re-run extraction, quality and export from archived responses without fetching.

        ``only_fingerprints`` limits the reset and re-extraction to the affected source
        requests; untouched records stay in place.  Callers must prove the scope from
        the dependency graph before using it.
        """
        if self._native_sse_response_policy and self._native_sse_response_policy.identity:
            raise ValueError("ordered SSE records are not archived HTTP responses and cannot be reprocessed")
        if any(isinstance(transformer, BuiltinAlias) for transformer in self._transformers):
            raise AliasRejectedError("builtin.copy_missing_alias requires a fresh one-page local run")

        if record_id is not None:
            from ._reprocess_source import reprocess_source

            return reprocess_source(self, record_id, run_id=run_id, choose_processor=extractors.choose_processor)

        # 只在有新回调时启用 progress tracker（不影响旧的 callback 语义）
        stages = (
            StageSpec(name="reprocess_extract", weight=7.0, display_name="重提取", has_items=True),
            StageSpec(name="reprocess_export",  weight=3.0, display_name="重导出", has_items=False),
        )
        tracker: ProgressTracker | None = None
        if on_progress is not None:
            tracker = ProgressTracker(list(stages), task_id=str(run_id or ""), on_event=on_progress)
            tracker.start()

        reprocess_started = time.monotonic()
        if run_id is None:
            latest = self.state.latest_run()
            run_id = str(latest["run_id"]) if latest else ""
        if not run_id:
            raise ValueError("No previous run is available for reprocessing")
        # This command only rebuilds native responses. Silently resetting a
        # verified artifact projection would lose it, even if its binary body
        # happens to have a raw archive. Also protect pre-ingress PDF receipts.
        from ..core.plugin_record_batch import batch_selection
        selected_batch = batch_selection(self.config.section("extract"))
        projected_rows = self.state.rows(
            "SELECT idempotency_key,payload_json FROM stage_checkpoints WHERE run_id=? "
            "AND stage='projected_records' AND json_array_length(payload_json,'$.record_ids')>0",
            (run_id,),
        )
        scoped_batch = selected_batch is not None and only_fingerprints is not None
        if scoped_batch:
            from ..core.plugin_record_batch import IDENTITY_FIELD
            for receipt in projected_rows:
                try:
                    payload = json.loads(receipt["payload_json"])
                    source_fp = payload.get("request_fingerprint") if isinstance(payload, dict) else None
                except (TypeError, ValueError):
                    source_fp = None
                    payload = {}
                if (not isinstance(source_fp, str) or not source_fp
                        or payload.get("identity_field") != IDENTITY_FIELD
                        or not isinstance(payload.get("producer_sha256"), str)):
                    scoped_batch = False
                    break
            if self.state.checkpoint(run_id, "plugin_batch_retry", "parent") is not None:
                scoped_batch = False
        pdf_projected = self.state.rows(
            "SELECT 1 FROM stage_checkpoints WHERE run_id=? AND stage='pdf' AND idempotency_key='pdf' "
            "AND json_extract(payload_json,'$.main_records.records')>0 LIMIT 1", (run_id,),
        )
        if (projected_rows and not scoped_batch) or pdf_projected:
            raise ValueError(
                "本次运行包含插件投影主记录，整轮重提取只能重放抓取响应。"
                "已保留原记录和导出；请在新的空白任务工作区重新运行，或仅对一条网页来源重提取。"
            )
        archive_rows = list(latest_source_archives(self.state, run_id))
        archived = {str(row["request_fingerprint"]) for row in archive_rows if row["raw_path"] is not None}
        existing = {
            str(row["request_fingerprint"])
            for row in self.state.rows(
                "SELECT DISTINCT request_fingerprint FROM records WHERE run_id=?", (run_id,)
            )
        }
        if only_fingerprints is not None:
            requested = frozenset(str(item) for item in only_fingerprints)
            existing &= requested
            observed = {str(row["request_fingerprint"]) for row in archive_rows}
            missing_requested = requested - observed
            if missing_requested:
                raise ValueError("Scope requested sources without observations: "
                                 + ", ".join(sorted(missing_requested)[:5]))
        missing_archives = existing - archived
        if missing_archives:
            raise RuntimeError(
                f"Cannot safely reset extraction: {len(missing_archives)} record sources "
                "lack a matching archive for the latest source version"
            )
        rows = [row for row in archive_rows if row["raw_path"] is not None
                and (only_fingerprints is None or str(row["request_fingerprint"]) in only_fingerprints)]
        if not rows:
            raise ValueError("No archived responses are available; enable incremental.archive_raw")
        prepared: list[tuple[dict[str, Any], Path]] = []
        workspace = self.workspace.resolve()
        for row in rows:
            # 复用统一的工作区包含性判据（`security.paths.require_workspace_path`）：
            # 相对 `raw_path` 必须按 **workspace** 解析，而不是进程 cwd。
            # 这里额外保留两条本地的强判据（文件必须存在、不得是链接）——
            # 它们不是「路径包含性」，统一工具不管，所以仍在此处判。
            try:
                path = require_workspace_path(
                    str(row["raw_path"]), root=workspace, what="归档响应"
                )
            except ValueError as exc:
                raise RuntimeError(
                    f"Archived response is unavailable or outside workspace: {row['raw_path']}"
                ) from exc
            if not path.is_file() or path.is_symlink():
                raise RuntimeError(f"Archived response is unavailable or outside workspace: {path}")
            digest = hashlib.sha256()
            with path.open("rb") as archived_file:
                while block := archived_file.read(1024 * 1024):
                    digest.update(block)
            if digest.hexdigest() != row["content_sha256"]:
                raise RuntimeError(f"Archived response hash mismatch; existing records were not reset: {path}")
            prepared.append((row, path))

        self.state.add_audit_event(
            "reprocess_records_started", run_id=run_id, actor="local-user",
            details={"responses": len(prepared)},
        )
        self._emit("before_reprocess", run_id=run_id, responses=len(prepared))
        processed = 0
        failures: list[tuple[CrawlRequest, Exception]] = []
        pending_writes: list[tuple[str, CrawlRequest, list[ExtractedRecord], tuple[str, ...], int]] = []

        def defer_sink_write(
            target_run: str, request: CrawlRequest, records: list[ExtractedRecord],
        ) -> None:
            if self.record_sinks.sinks:
                deduplicate_by, row_offset = pending_sink_options()
                pending_writes.append((target_run, request, records, deduplicate_by, row_offset))

        if tracker is not None:
            tracker.begin_stage("reprocess_extract", expected_items=len(prepared))
        try:
            with self.state.record_stage_transaction():
                reset = self.state.reset_record_stage(
                    run_id,
                    request_fingerprints=(tuple(sorted(only_fingerprints))
                                          if only_fingerprints is not None else None),
                )
                setup = (self.state.checkpoint(run_id, "setup", "setup") or {}).get("payload", {})
                self.state.save_checkpoint(run_id, "setup", "setup", {
                    **setup, "comparison_scope": _comparison_scope(self.config),
                    "semantic_settings": self.config.section("updates"),
                })
                for index, (row, path) in enumerate(prepared, 1):
                    request = CrawlRequest(
                        str(row["url"]),
                        meta={"_fingerprint_override": str(row["request_fingerprint"]), "reprocessed": True},
                    )
                    result = None
                    try:
                        body = path.read_bytes()
                        if hashlib.sha256(body).hexdigest() != row["content_sha256"]:
                            raise RuntimeError("Archived response changed after preflight")
                        result = FetchResult(
                            request, str(row["final_url"]), int(row["status_code"]),
                            {"content-type": archived_content_type(row)},
                            body, float(row["elapsed_seconds"] or 0),
                        )
                        # The archived bytes are the explicit local response selected
                        # by this task; the batch contract re-validates its local seed.
                        result.meta["local_import"] = True
                        self._handle_result(
                            run_id, result, 0, persist_response=False, discover=False,
                            write_records=defer_sink_write,
                        )
                        processed += 1
                    except Exception as exc:
                        self.diagnostics.failure(run_id, "reprocess", exc, request=request, result=result)
                        failures.append((request, exc))
                    if tracker is not None:
                        tracker.set_item_progress(index, len(prepared))
                    if callback:
                        callback(
                            "reprocess_progress",
                            {"processed": index, "total": len(prepared), "failures": len(failures)},
                        )
                if failures:
                    raise _IncompleteReprocessError
        except _IncompleteReprocessError:
            reset = {}
            exported = {}
            for request, error in failures:
                self.state.add_error(run_id, request, "reprocess", error)
                self._emit("on_error", run_id=run_id, stage="reprocess", error=error, request=request)
            if tracker is not None:
                tracker.fail("重提取未完成，已保留上次结果")
        else:
            if only_fingerprints is not None:
                self._rebuild_quality_stats(run_id)
                if selected_batch is not None:
                    self._refresh_scoped_projected_occurrences(run_id, [row for row, _ in prepared])
                else:
                    self._refresh_scoped_occurrences(run_id, [row for row, _ in prepared])
            for target_run, request, records, sink_dedup, sink_offset in pending_writes:
                self.record_sinks.write(
                    target_run, request, records, deduplicate_by=sink_dedup, row_offset=sink_offset,
                )
            if tracker is not None:
                tracker.end_stage("reprocess_extract")
                tracker.begin_stage("reprocess_export")
            exported = self._run_exports(run_id, force=True)
            if tracker is not None:
                tracker.end_stage("reprocess_export")
                tracker.finish()
        self.metrics.record_stage("reprocess", time.monotonic() - reprocess_started)
        delivery_incomplete = exported.get("delivery_outcome", {}).get("status") == "partial_success"
        summary = {
            "run_id": run_id,
            "status": "failed" if failures else "partial_success" if delivery_incomplete else "succeeded",
            "has_errors": bool(failures) or delivery_incomplete,
            "reprocessed_responses": processed,
            "manual_review_required": bool(reset.get("preserved_records")),
            "failures": len(failures),
            "export_refreshed": not failures and not delivery_incomplete,
            "reset": reset,
            **self.state.stats(run_id),
            "export": exported,
            "storage_warnings": list(self.record_sinks.errors),
        }
        self.state.add_audit_event(
            "reprocess_records_finished", run_id=run_id, actor="local-user", details=summary
        )
        self._emit("after_reprocess", run_id=run_id, summary=summary)
        if callback:
            callback("reprocess_completed", summary)
        return summary

    def _start_budgeted_run(self, *, resume: bool, task_budget: dict[str, Any] | None,
                            _template_launch_details: dict[str, Any] | None = None) -> str:
        task_id = str(self.config.section("project").get("task_id", ""))
        evidence = {"_template_launch_details": _template_launch_details} if _template_launch_details is not None else {}
        if task_budget is not None:
            # The workspace/DB lease excludes another Pipeline for the entire
            # lifetime. Compare again in the same transaction as run creation.
            path = str(self.config.path)
            cap = self._task_request_cap
            if cap is None:
                raise ValueError("任务级请求额度配置已经改变")
            with self.state.record_stage_transaction():
                requests, body_used = self.state.task_egress_usage(task_id, path, cap, self._task_body_cap)
                if requests != task_budget["requests"] or (body_used is not None and body_used != task_budget["bytes"]):
                    raise ValueError("任务级网络额度回执已变更，未开始采集")
                run_id = self.state.start_run(self.config.project_name, path, task_id=task_id, resume=resume,
                                              initial_egress_budget=task_budget, **evidence)
                self.state.advance_task_request_head(run_id)
                return run_id
        return self.state.start_run(self.config.project_name, str(self.config.path),
                                    task_id=task_id, resume=resume, **evidence)

    def _scoped_request_budget(
        self, prior: dict[str, Any] | None, *, stream_scope: str = "",
    ) -> dict[str, Any] | None:
        cap = self._task_request_cap
        if cap is None:
            return None
        body_cap = self._task_body_cap
        requests, body_used = self.state.task_egress_usage(
            str(self.config.section("project").get("task_id", "")), str(self.config.path), cap, body_cap,
        )
        if self.egress.maximum_requests != cap:
            raise ValueError("任务级请求额度归属或配置已经改变")
        if requests >= cap:
            raise TaskRequestBudgetExhaustedError("任务级网络请求额度已用尽，未开始采集")
        fields = {"request_scope": "task"}
        if body_cap is not None:
            if body_cap != self.egress.maximum_bytes or body_used is None:
                raise ValueError("任务级响应正文额度归属或配置已经改变")
            if body_used >= body_cap:
                raise TaskQuotaExhaustedError("任务级响应正文额度已用尽，未开始采集")
            fields["body_scope"] = "task"
        if stream_scope:
            fields["stream_scope"] = stream_scope
        # With only request scope enabled, body bytes still carry solely on
        # explicit resume, exactly as before.
        body_bytes = body_used if body_used is not None else (prior["bytes"] if prior is not None else 0)
        return {"version": 1, "requests": requests, "maximum_requests": cap,
                "bytes": body_bytes, "maximum_bytes": self.egress.maximum_bytes, **fields}

    def _bind_request_budget(
        self, run_id: str, previous: dict[str, Any] | None, *, scoped: bool = False, stream_scope: str = "",
    ) -> None:
        fields = {"request_scope": "task"} if scoped else {}
        if scoped and self._task_body_cap is not None:
            fields["body_scope"] = "task"
        if stream_scope:
            fields["stream_scope"] = stream_scope
        self.egress.bind_budget(previous, lambda payload: self.state.save_checkpoint(
            run_id, "egress_budget", "task", {**payload, **fields},
        ))

    def _prior_budget(self, stream_scope: str = "") -> dict[str, Any] | None:
        previous = self.state.previous_task_budget(
            self.config.project_name, str(self.config.path),
            str(self.config.section("project").get("task_id", "")),
            required=bool(stream_scope or self.egress.maximum_requests or self.egress.maximum_bytes),
            stream_scope=stream_scope,
        )
        if previous is not None:
            for key in ("maximum_requests", "maximum_bytes"):
                if type(previous.get(key)) is not int or previous[key] < 0:
                    raise ValueError("旧版额度上限不可核验，无法安全续跑")
                if previous[key] and not getattr(self.egress, key):
                    raise ValueError("不能在续跑时清除已有的网络额度")
        return previous

    def _run_stream(
        self,
        *,
        max_pages: int,
        resume: bool = False,
        callback: Callable[[str, dict[str, Any]], None] | None = None,
        should_stop: Callable[[], bool] | None = None,
        on_progress: Callable[[TaskProgressEvent], None] | None = None,
    ) -> dict[str, Any]:
        # A stream event is one poll response or SSE/WS message, not an output
        # row. All seeds share one window; EgressBroker still owns network caps.
        response_policy = native_sse_response_policy(self.config)
        if response_policy != self._native_sse_response_policy:
            raise ValueError("原生 SSE 响应流额度的有效配置在初始化后发生变化")
        if response_policy is not None:
            from ..sources.sources import GenericSource

            if resume or type(self.source) is not GenericSource or self._auth_provider is not None:
                raise ValueError("原生 SSE 响应流额度必须使用内置源且不支持续跑或身份提供者")
        source = self.config.section("source")
        messages, duration = stream_limits(source)
        scope = _comparison_scope(self.config)
        ordered = None
        if response_policy is not None and response_policy.identity is not None:
            if self.record_sinks.sinks:
                raise ValueError("受信 SSE 不允许未绑定幂等回执的外部写入器")
            ordered = OrderedSse(self.config, self.state, scope)
            ordered.require_delivery()
        prior = self._prior_budget(scope) if resume else None
        consumed = 0
        elapsed = 0.0
        if prior is not None:
            window = prior.get("window")
            if not isinstance(window, dict):
                raise ValueError("上次流式窗口的预算回执无效")
            previous_events = window.get("cumulative_events")
            previous_seconds = window.get("cumulative_seconds")
            if (type(previous_events) is not int or not 0 <= previous_events <= messages
                    or not isinstance(previous_seconds, (float, int)) or isinstance(previous_seconds, bool)
                    or not math.isfinite(previous_seconds)
                    or previous_seconds < 0):
                raise ValueError("上次流式窗口的预算回执无效")
            consumed, elapsed = previous_events, previous_seconds
        maximum = stream_event_capacity(messages - consumed, max_pages)
        if elapsed >= duration:
            raise ValueError("流式任务的时间预算已用尽，未开始采集")
        if prior is not None:
            for key, ceiling in (("requests", self.egress.maximum_requests), ("bytes", self.egress.maximum_bytes)):
                if type(prior.get(key)) is not int or prior[key] < 0:
                    raise ValueError("上次流式任务的网络额度回执无效")
                if ceiling and prior[key] >= ceiling:
                    raise TaskQuotaExhaustedError("流式任务的网络额度已用尽，未开始采集")
        task_budget = self._scoped_request_budget(prior, stream_scope=scope)
        self.resource_guard.check(force=True)
        stream_control = self.run_control.reset()
        self.egress.reconnect_task()
        with self.state.record_stage_transaction() if ordered else nullcontext():
            run_id = self._start_budgeted_run(resume=resume, task_budget=task_budget)
            if ordered:
                ordered.bind(run_id)
        self.registry.bind_plugin_run(run_id)

        stages = (
            StageSpec(name="stream_ingest", weight=1.0, display_name="流式接收", has_items=True),
            StageSpec(name="stream_export", weight=1.0, display_name="流式导出", has_items=False),
        )
        tracker: ProgressTracker | None = None
        if on_progress is not None:
            tracker = ProgressTracker(list(stages), task_id=run_id, on_event=on_progress)
            tracker.start()
            tracker.begin_stage("stream_ingest")

        total = 0
        completed = 0
        status = "succeeded"
        started = time.monotonic()
        deadline = started + (duration - elapsed)
        timed_out = False

        def continuing() -> bool:
            nonlocal status, timed_out
            if status == "cancelled":
                return False
            if not self.run_control.wait_if_paused() or (should_stop and should_stop()):
                status = "cancelled"
                return False
            if time.monotonic() >= deadline:
                timed_out = True
                return False
            return True

        try:
            self._bind_request_budget(run_id, task_budget if task_budget is not None else prior,
                                      scoped=task_budget is not None, stream_scope=scope)
            if callback and self.state.working_records_enabled:
                callback("working_run_started", {"run_id": run_id})
            self._emit("before_run", run_id=run_id, resume=resume, retry_failed=False)
            skipped_seed = False
            for request in self.source.seed():
                if completed >= maximum or not continuing():
                    skipped_seed = True
                    break
                self.resource_guard.check()
                if response_policy is not None:
                    require_native_sse_request(request, response_policy)
                if self._auth_provider is not None and self.config.source_kind != "long_poll":
                    request = prepare_request(self._auth_provider, request)
                if is_private_target(request.url) and not self.config.section("http").get("allow_private_network", False):
                    raise PermissionError("默认禁止访问本机、内网或保留地址")
                if self.config.source_kind in {"sse", "websocket"}:
                    policy_url = request.url.replace("wss://", "https://", 1).replace("ws://", "http://", 1)
                    allowed, reason = self.scope.allowed(policy_url, policy_url)
                    if not allowed:
                        raise PermissionError(reason)
                    if self.config.source_kind == "sse" and not self.robots.allowed(policy_url):
                        raise PermissionError("robots.txt不允许SSE地址，或robots检查失败且配置为fail-closed")
                if self.config.source_kind == "long_poll":
                    bound_read = ("duration_seconds" in source and self._auth_provider is None and not self.config.trial
                                  and not source.get("login") and not source.get("auth_check")
                                  and not self.config.section("session").get("persist_cookies"))
                    for _ in range(maximum - completed):
                        if not continuing():
                            break
                        try:
                            result = (self._fetch_checked(run_id, request, source_deadline=deadline) if bound_read
                                      else self._fetch_checked(run_id, request))
                        except SourceReadWindowExpired:
                            if not bound_read or time.monotonic() < deadline:
                                raise
                            timed_out = True
                            break
                        except TaskStoppedError:
                            if not self.run_control.read().get("stop_requested"):
                                raise
                            status = "cancelled"
                            break
                        # Successful network I/O can still return too late
                        # for this source window. Do not stage that observation.
                        if time.monotonic() >= deadline:
                            timed_out = True
                            break
                        _updates_stream = self.config.section("updates")
                        self.state.save_response(
                            run_id, result, None,
                            detect_same_url_changes=bool(
                                _updates_stream.get("detect_same_url_changes", True)
                            ),
                            keep_versions=bool(_updates_stream.get("keep_versions", True)),
                        )
                        processor_name = extractors.choose_processor(result)
                        collected = []
                        if processor_name in self.registry.processors:
                            records = self._processor(processor_name).process(result).records
                            for transformer in self._transformers:
                                records = [transform_record(transformer, record) for record in records]
                            collected.extend(records)
                        saved, event = accept_stream_records(self.state, run_id, request, collected)
                        total += saved
                        self.record_sinks.write(run_id, event, collected)
                        self._emit(
                            "after_extract", run_id=run_id, result=None, records=collected,
                            count=len(collected), processor="stream",
                        )
                        completed += 1
                        if tracker is not None:
                            tracker.set_item_progress(completed, maximum)
                        if callback:
                            callback(
                                "stream_progress",
                                {"processed": completed, "limit": maximum, "messages": total},
                            )
                else:
                    if not continuing():  # Scope and robots checks can consume the window.
                        break
                    try:
                        if self.config.source_kind == "sse":
                            stream_results = collect_sse(
                                self.config, request, should_continue=continuing,
                                egress=self.egress, max_messages=maximum - completed, source_deadline=deadline,
                                native_response_policy=response_policy,
                                last_event_id=(ordered.cursor or None) if ordered else None,
                            )
                        else:
                            stream_results = collect_websocket(
                                self.config, request, should_continue=continuing,
                                egress=self.egress, max_messages=maximum - completed,
                            )
                    except TaskStoppedError:
                        if not self.run_control.read().get("stop_requested"):
                            raise
                        status = "cancelled"
                        break
                    batches: list[list[ExtractedRecord]] = []
                    for item in stream_results:
                        # Already read from the socket; stop before the next local commit.
                        if (status == "cancelled" or not self.run_control.wait_if_paused()
                                or (should_stop and should_stop())):
                            status = "cancelled"
                            break
                        if completed >= maximum:
                            break
                        if ordered and not ordered.observe(item):
                            completed += 1
                            continue
                        # collect_sse/collect_websocket 返回结构化 ExtractedRecord；
                        # 其 data 已是最终记录载荷，序列化为 JSON body 供 processor 处理。
                        result = FetchResult(
                            request, request.url, 200, {"content-type": "application/json"},
                            json.dumps(item.data, ensure_ascii=False).encode("utf-8"),
                            float(item.evidence.get("elapsed", 0) or 0),
                        )
                        result.meta.update(item.evidence)
                        processor_name = extractors.choose_processor(result)
                        collected = []
                        if processor_name in self.registry.processors:
                            records = self._processor(processor_name).process(result).records
                            for transformer in self._transformers:
                                records = [transform_record(transformer, record) for record in records]
                            collected.extend(records)
                        if ordered:
                            batches.append(collected)
                        else:
                            saved, event = accept_stream_records(self.state, run_id, request, collected)
                            total += saved
                            self.record_sinks.write(run_id, event, collected)
                        completed += 1
                        if tracker is not None:
                            tracker.set_item_progress(completed, maximum)
                        if callback:
                            callback(
                                "stream_progress",
                                {"processed": completed, "limit": maximum, "messages": total},
                            )
                    if ordered and status != "cancelled" and continuing():
                        total += ordered.commit(run_id, request, batches, stream_control["generation"])
            if ordered and tracker is not None:
                tracker.end_stage("stream_ingest")
                tracker.begin_stage("stream_export")
            continuing()  # Also check a stop arriving during the final poll/callback.
            stopped_before_export = False
            if ordered and status == "cancelled":
                stopped_before_export = ordered.note_cooperative_stop(run_id, stream_control["generation"])
            if status == "cancelled":
                self.egress.disconnect_task()
            elif skipped_seed or timed_out or (completed == maximum < messages):
                status = "partial_success"
            budget = {
                "maximum_events": maximum, "processed_events": completed,
                "cumulative_events": consumed + completed,
                "cumulative_seconds": elapsed + (time.monotonic() - started),
                "continuity": "unverified", "resumed": resume,
                "event_limit_reached": completed >= maximum, "deadline_reached": timed_out,
                "skipped_seed": skipped_seed, "source_coverage": "bounded_observation",
            }
            if ordered:
                cursor = ordered.cursor
                if status == "cancelled":
                    accepted = self.state.checkpoint(run_id, "ordered_sse_v1", "cursor")
                    if accepted:
                        cursor = accepted["payload"]["start"] - 1
                        budget["unpublished_candidate_events"] = accepted["payload"]["cursor"] - cursor
                budget.update(continuity="ordered-decimal-v1", cursor=cursor,
                              replayed_events=ordered.replayed)
                if stopped_before_export:
                    budget["cooperative_prepublication_stop"] = True
            self.state.save_checkpoint(run_id, "stream_budget", "stream_budget", budget)
            if tracker is not None and not ordered:
                tracker.end_stage("stream_ingest")
                tracker.begin_stage("stream_export")
            exported = self._stage_exports(run_id, status, completed, None, callback, stream_budget=budget)
            if tracker is not None:
                tracker.end_stage("stream_export")
                if status == "cancelled":
                    tracker.cancel()
                else:
                    tracker.finish()
            # _stage_exports already committed the detailed summary and exact terminal state.
            return exported
        except KeyboardInterrupt:
            status = "cancelled"
            self.egress.disconnect_task()
            self.state.finish_run(run_id, status, {"processed": completed})
            if tracker is not None:
                tracker.cancel()
            raise
        except Exception as exc:
            status = "failed"
            self.egress.disconnect_task()
            self.diagnostics.failure(run_id, "stream", exc)
            self._emit("on_error", run_id=run_id, stage="stream", error=exc, request=None)
            summary = {"run_id": run_id, "status": status, "processed": completed, "error": str(exc), **self.state.stats(run_id)}
            if self._failed_delivery is not None and self._failed_delivery[0] == run_id:
                summary["export"] = self._failed_delivery[1]
            # Keep the previous rolling report paired with its delivery; this failure
            # still has its own run-local state and diagnostics.
            if response_policy is None and not resume and not isinstance(exc, TaskQuotaExhaustedError):
                self._write_pipeline_summary(summary)
            self.state.finish_run(run_id, status, summary)
            if tracker is not None:
                tracker.fail(str(exc))
            raise
