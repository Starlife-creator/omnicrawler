from __future__ import annotations

import json
import threading
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

# ★ 2026-11-25：`Pipeline` / `export_all` / `run_sample` / `RunControl` /
# `session_lease` / `egress_audit_report` 改为**函数内惰性导入**。
#
# 为什么：`..pipeline` 整条导入链实测 **342 ms**（含 bs4 66ms、core.config 60ms、
# extraction 75ms…），而本模块被 `gui/main.py` 在**模块顶层**导入。
# 结果是：用户双击图标 → 还没看到任何界面，就先付了这 342ms。
#
# 这些名字只在下面几个方法里用到（run/sample/export/resume…），
# 而 GUI 冷启动时一个都不调用。**能推迟到真正需要时再付的，就不要在导入期付。**
#
# 类型标注需要的名字放 `TYPE_CHECKING`。
from typing import TYPE_CHECKING, Any

from ..core.config import AppConfig, load_config, validate_config
from ..core.errors import WorkspaceCreateDeniedError
from ..core.utils import atomic_write, utcnow
from ..pipeline_ops.desktop_trial import DesktopTrial
from ..pipeline_ops.plan_compiler import TaskPlan, compile_task_plan, diff_plans
from ..pipeline_ops.run_limits import STREAM_SOURCE_KINDS, page_limit, stream_event_capacity, stream_limits
from ..pipeline_ops.task_ir import TaskIR
from ..state import StateStore

if TYPE_CHECKING:  # 仅类型标注；运行时由下面的 __getattr__ 按需加载
    from ..templates.launch_receipt import VerifiedLocalTemplateLaunch


#: 惰性模块属性表：名字 -> (模块路径, 属性名)。
#:
#: ★ 2026-11-25：为什么用模块级 `__getattr__`（PEP 562）而不是函数内 import。
#:
#: 函数内导入虽然也省了导入时间，但**破坏了两件事**：
#:
#: 1. `from ...application_service import Pipeline` 不再成立（模块上没有这个属性）；
#: 2. `monkeypatch.setattr(module, "Pipeline", Fake)` 失效 —— 函数内的
#:    `from ..pipeline import Pipeline` 不经过模块属性查找，patch 打不中。
#:    本会话实测：这个改动让 `test_run_finished_event.py` 的两条守卫直接报
#:    `AttributeError: module has no attribute Pipeline`。
#:
#: `__getattr__` 两者都保住：属性第一次被访问时才真正 import，之后缓存在 globals 里。
#: 于是「导入期零成本」与「模块属性可 patch」同时成立。
_LAZY_ATTRS: dict[str, tuple[str, str]] = {
    "Pipeline": ("..pipeline", "Pipeline"),
    "export_all": ("..pipeline.exporters", "export_all"),
    "run_sample": ("..pipeline_ops.preflight", "run_sample"),
    "RunControl": ("..runtime.run_control", "RunControl"),
    "session_lease": ("..fetching.session_lease", "session_lease"),
    "egress_audit_report": ("..security.security_audit", "egress_audit_report"),
}


def _lazy(name: str) -> Any:
    """取一个惰性模块属性，**先查 `globals()`**。

    为什么先查 globals：`monkeypatch.setattr(module, "Pipeline", Fake)` 写的就是
    `module.__dict__`，也就是本模块的 `globals()`。先查它，patch 才打得中。

    注意：模块级 `__getattr__`（PEP 562）只对**模块属性访问**生效；
    函数体里的裸名字 `Pipeline(...)` 走的是 globals 查找，**不经过 `__getattr__`**。
    所以函数体内必须显式调用本函数取值，不能指望 `__getattr__`。
    """
    existing = globals().get(name)
    if existing is not None:
        return existing
    module_path, attr = _LAZY_ATTRS[name]
    import importlib

    value = getattr(importlib.import_module(module_path, __package__), attr)
    globals()[name] = value
    return value


def __getattr__(name: str) -> Any:
    """按需加载重模块属性（PEP 562），供 `from ...application_service import X`。

    只有 `_LAZY_ATTRS` 里的名字会被拦；其余名字抛 `AttributeError`（保持正常语义）。
    """
    if name not in _LAZY_ATTRS:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return _lazy(name)


@dataclass(frozen=True, slots=True)
class ApplicationEvent:
    category: str
    name: str
    timestamp: str
    payload: dict[str, Any]


EventSink = Callable[[dict[str, Any]], None]


class ApplicationService:
    """Public-shaped application boundary shared by CLI, GUI and the future SDK."""

    def __init__(self, config_path: str | Path, *, event_sink: EventSink | None = None) -> None:
        self.config_path = Path(config_path).expanduser().resolve()
        self.event_sink = event_sink
        self._config_cache: AppConfig | None = None
        self._desktop_trial: DesktopTrial | None = None
        self._config_signature: tuple[int, int] | None = None
        # B-P3-6：配置缓存按 mtime/size 判定，跨线程 reload 竞争由 RLock 串行化。
        self._config_lock = threading.RLock()
        # Stop may arrive before Pipeline.run resets the cross-process control
        # file. Keep a service-local event so that request cannot be lost.
        self._stop_requested = threading.Event()

    def _ensure_config(self) -> AppConfig:
        """Return cached config dict, reloading only when the file mtime has changed."""
        with self._config_lock:
            if self._desktop_trial is not None:
                if self._config_cache is None:
                    self._config_cache = self._desktop_trial.load(self.config_path)
                return self._config_cache
            try:
                stat = self.config_path.stat()
                signature = (stat.st_mtime_ns, stat.st_size)
            except OSError:
                signature = (0, 0)
            if self._config_cache is None or signature != self._config_signature:
                self._config_cache = load_config(self.config_path)
                self._config_signature = signature
            return self._config_cache

    def reload(self) -> None:
        """Reset the cached config so the next access re-reads the file."""
        with self._config_lock:
            self._config_cache = None
            self._config_signature = None

    def load(self) -> dict[str, Any]:
        config = self._ensure_config()
        return {"config": _public_config(config), "ir": TaskIR.from_config(config.raw).to_mapping()}

    def validate(self) -> dict[str, Any]:
        config = self._ensure_config()
        errors, warnings = validate_config(config)
        plan = compile_task_plan(TaskIR.from_config(config.raw))
        return {
            "ok": not errors and not plan.conflicts,
            "errors": [*errors, *plan.conflicts],
            # ★ 2026-12-03：迁移笔记也得回去。此前它只进了 `AppConfig.migration_notes`，
            #   而全仓没有一处读它 —— 于是「config_version 比本体新」这意味着什么，
            #   用户从 `validate` 的输出里完全看不到。
            "warnings": [*warnings, *plan.warnings, *config.migration_notes],
            "plan_hash": plan.plan_hash,
        }

    def compile(self, *, available_capabilities: list[str] | None = None) -> dict[str, Any]:
        config = self._ensure_config()
        plan = compile_task_plan(TaskIR.from_config(config.raw), available_capabilities=available_capabilities)
        self._emit("stage", "plan_compiled", {"plan_hash": plan.plan_hash, "conflicts": list(plan.conflicts)})
        return plan.to_mapping()

    def diff(self, other_config: str | Path) -> dict[str, Any]:
        before = self._plan()
        other = ApplicationService(other_config)._plan()
        return {"before_hash": before.plan_hash, "after_hash": other.plan_hash, "changes": diff_plans(before, other)}

    def run(self, *, resume: bool = False, retry_failed: bool = False, require_sample_match: bool = False,
            max_pages: int | None = None, callback: Callable[[str, dict[str, Any]], None] | None = None,
            lifecycle_callback: Callable[[str, dict[str, Any]], None] | None = None,
            retry_batch_from: str | None = None) -> dict[str, Any]:
        try:
            return self._run_loaded_config(
                self._ensure_config(), resume=resume, retry_failed=retry_failed,
                require_sample_match=require_sample_match, max_pages=max_pages, callback=callback,
                lifecycle_callback=lifecycle_callback, retry_batch_from=retry_batch_from,
            )
        finally:
            # The service normally owns one run; do not leak a stale stop into a
            # later run when a caller reuses this instance after completion.
            self._stop_requested.clear()

    def _run_loaded_config(
        self, config: AppConfig, *, resume: bool = False, retry_failed: bool = False,
        require_sample_match: bool = False, max_pages: int | None = None,
        callback: Callable[[str, dict[str, Any]], None] | None = None,
        lifecycle_callback: Callable[[str, dict[str, Any]], None] | None = None,
        retry_batch_from: str | None = None, _template_launch: VerifiedLocalTemplateLaunch | None = None,
    ) -> dict[str, Any]:
        if _template_launch is not None:
            _template_launch.start_details(config)
            if any((resume, retry_failed, max_pages is not None, callback is not None,
                    lifecycle_callback is not None, retry_batch_from is not None, self.event_sink is not None)):
                raise ValueError("已验模板启动仅支持新任务")
        plan = compile_task_plan(TaskIR.from_config(config.raw))
        self._require_runnable(plan)
        from .offline_dependency_resolution import resolve_local_dependencies

        local = resolve_local_dependencies(config)
        revoked = [
            d for d in local.get("dependencies", [])
            if d.get("status") == "revoked" and d.get("required")
        ]
        if revoked:
            raise ValueError("本地已知撤销阻止所需能力（未访问市场）："
                             + "；".join(f"{d['id']}: {d['detail']}" for d in revoked))
        unlocked = [
            d for d in local.get("dependencies", [])
            if d.get("status") in {"missing_required", "unverified", "unconfirmed"} and d.get("required")
        ]
        if unlocked:
            raise ValueError("缺少锁定的运行依赖（未访问市场）："
                             + "；".join(f"{d['id']}: {d['detail']}" for d in unlocked))
        from ..templates.evidence import requires_formal_trial

        require_sample_match = requires_formal_trial(config.raw) or require_sample_match
        desktop_scope = None
        if self._desktop_trial is not None:
            if resume or retry_failed or max_pages is not None or retry_batch_from is not None:
                raise ValueError("桌面试跑只能用于同一新任务")
            desktop_scope = self._desktop_trial.verify(config, plan.plan_hash, exact_required=require_sample_match)
            require_sample_match = desktop_scope == "exact"
        elif require_sample_match:
            from ..pipeline_ops.trial import require_matching_trial

            if max_pages is not None and max_pages != config.section("crawl")["max_pages"]:
                raise ValueError("页数覆盖与最近一次试跑计划不一致，请保存新预算后重新试跑")
            require_matching_trial(config, plan.plan_hash)
        self._emit("stage", "run_started", {"plan_hash": plan.plan_hash})
        pipeline_cls = _lazy("Pipeline")
        terminal = {"plan_hash": plan.plan_hash, "status": "unknown"}
        try:
            if (not (resume or retry_failed or config.trial or require_sample_match)
                    and self._desktop_trial is None and retry_batch_from is None
                    and "plugin_batch" not in config.section("extract")
                    and not config.raw.get("transformers") and config.source_kind not in {"redis", "scrapy"}):
                # Reject known-invalid fresh input before construction can
                # open a configured sink. Stateful/derived gates stay in run().
                limit = page_limit(config.section("crawl"), max_pages)
                if config.source_kind in STREAM_SOURCE_KINDS:
                    messages, _ = stream_limits(config.section("source"))
                    stream_event_capacity(messages, limit)
            try:
                pending_pipeline = pipeline_cls(config)
            except WorkspaceCreateDeniedError as exc:
                terminal.update(status="failed", failure_stage="workspace_create", reason=exc.code)
                raise
            with pending_pipeline as pipeline:
                if lifecycle_callback is not None:
                    target = lifecycle_callback
                    # Progress callbacks and lifecycle hooks are separate
                    # channels. Register on this pipeline instance only.
                    def fetched(**context: Any) -> None:
                        target("after_fetch", {"engine": context.get("engine"),
                                               "escalated": bool(context.get("escalated", False))})
                    def extracted(**context: Any) -> None:
                        from ..quality.output_metrics import record_quality_counts
                        counts = record_quality_counts(getattr(record, "evidence", {}) for record in context.get("records", []))
                        target("after_extract", {"count": context.get("count", 0), "output_quality": counts})
                    pipeline.registry.register_hook("after_fetch", fetched)
                    pipeline.registry.register_hook("after_extract", extracted)
                should_stop = self._stop_requested.is_set
                if _template_launch is not None:
                    result = pipeline.run(_template_launch=_template_launch, should_stop=should_stop)
                elif retry_batch_from is None:
                    result = pipeline.run(resume=resume, retry_failed=retry_failed, max_pages=max_pages,
                                          callback=callback, should_stop=should_stop)
                else:
                    result = pipeline.run(resume=resume, retry_failed=retry_failed, max_pages=max_pages,
                                          callback=callback, retry_batch_from=retry_batch_from,
                                          should_stop=should_stop)
            if result.get("status") in ("succeeded", "partial_success") and isinstance(result.get("run_id"), str):
                try:
                    from ..quality.delivery_privacy import delivery_privacy
                    from .record_dependencies import persist_dependency_index
                    persist_dependency_index(config.workspace, result["run_id"], privacy=delivery_privacy(config), config=config)
                except Exception:  # noqa: BLE001 - derived index must not fail a committed run
                    pass
            self._write_binding(config, formal_plan_hash=plan.plan_hash)
            result_status = result.get("status")
            terminal["status"] = result_status if isinstance(result_status, str) else "unknown"
            return {**result, "plan_hash": plan.plan_hash,
                    "execution": {"max_pages": config.section("crawl").get("max_pages") if max_pages is None else max_pages,
                                  "resume": resume, "retry_failed": retry_failed, "bound_to_trial": require_sample_match,
                                  **({"desktop_trial_scope": desktop_scope} if desktop_scope else {})}}
        finally:
            # S2.5.36：异常路径也发 run_finished，监听方不再永久等待
            self._emit("stage", "run_finished", terminal)

    def sample(self, *, pages: int = 3) -> dict[str, Any]:
        config = self._ensure_config()
        plan = compile_task_plan(TaskIR.from_config(config.raw))
        self._require_runnable(plan)
        result = _lazy("run_sample")(config, pages=pages)
        self._emit("progress", "sample_finished", {"plan_hash": plan.plan_hash, "pages": pages,
                                                    "accepted": result.get("ok") is True})
        return {**result, "plan_hash": plan.plan_hash}

    def pause(self) -> dict[str, Any]:
        return self._control("pause")

    def resume(self) -> dict[str, Any]:
        return self._control("resume")

    def stop(self) -> dict[str, Any]:
        self._stop_requested.set()
        return self._control("stop")

    def query(self) -> dict[str, Any]:
        config = self._ensure_config()
        database = config.workspace / "state.sqlite3"
        state_result: dict[str, Any] = {"status": "not_started"}
        if database.is_file():
            with StateStore(database) as state:
                state_result = {"latest_run": state.latest_run(), "totals": state.stats()}
        return {"run": state_result, "security": _lazy("egress_audit_report")(config.workspace / "logs" / "egress-audit.jsonl")}

    def record_occurrences(
        self, run_id: str, record_id: str, *, business_fields: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Read verified source coordinates without opening a mutable StateStore or contacting the source."""
        from .occurrence_lineage import read_record_occurrences

        return read_record_occurrences(
            self._ensure_config().workspace, run_id, record_id, business_fields=business_fields,
        )

    def dependency_impact(self, run_id: str, changed_nodes: list[str] | tuple[str, ...]) -> dict[str, Any]:
        """Report downstream affected K17 nodes; never executes a recomputation."""
        from .record_dependencies import dependency_impact
        return dependency_impact(self.record_dependencies(run_id), changed_nodes)

    def recompute_after_dependency_change(
        self, run_id: str, changed_nodes: list[str] | tuple[str, ...], *,
        authorization_scope: str | None = None,
    ) -> dict[str, Any]:
        """Explicit scope-declared recompute entry; auth_verified stays false.

        A complete, known dependency graph narrows re-extraction to the affected
        source responses (still from archived bodies, no new network fetches).
        Unknown nodes, missing edges or unmodelled capabilities keep the full-task
        fallback. The graph is rebuilt afterwards so later impact calls see the new
        provenance; a failed scoped reset never claims partial success.
        """
        impact = self.dependency_impact(run_id, changed_nodes)
        if authorization_scope != "task":
            raise PermissionError("依赖变更重算需要显式 task 范围声明")
        from ..fetching.session_lease import session_lease
        config = self._ensure_config()
        with session_lease(config.workspace):
            pass  # real host exclusivity check; this is not a user authorization proof
        if not impact["impacted_nodes"] and not impact["requires_full_recompute"]:
            return {"scope_requirement_checked": True, "auth_verified": False, "workspace_lease_acquired": True,
                    "impact": impact, "status": "no_impact"}
        if impact["requires_full_recompute"]:
            result = self.run()
            return {"scope_requirement_checked": True, "auth_verified": False, "workspace_lease_acquired": True,
                    "impact": impact, "recompute_mode": "full_task",
                    "status": result.get("status"), "run_id": result.get("run_id"), "result": result}
        from ..quality.delivery_privacy import delivery_privacy
        from ..state import StateStore
        from .record_dependencies import persist_dependency_index
        database = config.workspace / "state.sqlite3"
        stale_sources = False
        with StateStore(database) as state:
            records = list(impact["impacted_records"])
            fingerprints: set[str] = set()
            if records:
                marks = ",".join("?" for _ in records)
                fingerprints = {
                    str(row["request_fingerprint"]) for row in state.rows(
                        f"SELECT DISTINCT request_fingerprint FROM records "
                        f"WHERE run_id=? AND record_id IN ({marks})", (run_id, *records))
                }
            if fingerprints and config.source_kind == "file":
                # Never re-extract a stale archive for a local file whose bytes moved on:
                # without a matching observation the complete-graph shortcut is unsafe.
                import hashlib
                from urllib.parse import unquote, urlsplit

                from ..pipeline._reprocess_source import latest_source_archives
                for archive in latest_source_archives(state, run_id):
                    if (str(archive["request_fingerprint"]) not in fingerprints
                            or archive.get("raw_path") is None):
                        continue
                    parsed = urlsplit(str(archive["url"]))
                    if parsed.scheme != "file":
                        continue
                    raw = unquote(parsed.path)
                    if raw[:1] == "/" and len(raw) > 2 and raw[2] == ":":
                        raw = raw[1:]
                    target = Path(raw)
                    if target.is_file() and hashlib.sha256(target.read_bytes()).hexdigest() != str(archive["content_sha256"]):
                        stale_sources = True
                        break
        if stale_sources:
            result = self.run()
            return {"scope_requirement_checked": True, "auth_verified": False,
                    "workspace_lease_acquired": True, "impact": impact,
                    "recompute_mode": "full_task", "fallback_reason": "local_source_changed",
                    "status": result.get("status"), "run_id": result.get("run_id"), "result": result}
        if not fingerprints:
            # Only the delivery node changed; re-export from the same records.
            with StateStore(database) as state:
                result = _lazy("export_all")(config, state, run_id)
            return {"scope_requirement_checked": True, "auth_verified": False,
                    "workspace_lease_acquired": True, "impact": impact,
                    "recompute_mode": "scoped_delivery", "status": "succeeded",
                    "run_id": run_id, "result": result}
        with _lazy("Pipeline")(config) as pipeline:
            result = pipeline.reprocess_records(run_id, only_fingerprints=frozenset(fingerprints))
        index = persist_dependency_index(config.workspace, run_id, privacy=delivery_privacy(config),
                                         config=config)
        return {"scope_requirement_checked": True, "auth_verified": False, "workspace_lease_acquired": True,
                "impact": impact, "recompute_mode": "scoped_reprocess",
                "status": result.get("status"), "run_id": run_id, "result": result,
                "scoped": {"records": records, "fingerprints": len(fingerprints),
                           "reset": result.get("reset")},
                "dependency_index": index}

    def record_dependencies(self, run_id: str) -> dict[str, Any]:
        """Rebuild read-only observation-to-delivery edges from durable receipts."""
        from ..quality.delivery_privacy import delivery_privacy
        from .record_dependencies import record_dependency_report

        config = self._ensure_config()
        return record_dependency_report(config.workspace, run_id, privacy=delivery_privacy(config), config=config)

    def export(self, run_id: str | None = None, *, retry_exporter: str | None = None) -> dict[str, Any]:
        config = self._ensure_config()
        if retry_exporter is not None and not run_id:
            raise ValueError("单项补导须显式指定 --run-id")
        database = config.workspace / "state.sqlite3"
        if not database.is_file():
            # S2.5.35：空库显式报错，不再静默创建空库返回空结果
            raise FileNotFoundError(
                f"断点数据库不存在: {database}。请先运行采集任务（omnicrawler run -c <配置>）再导出。"
            )
        from ..core.native_sse_policy import native_sse_response_policy
        from ..pipeline.ordered_sse import check_existing_subscription
        from ..pipeline_ops.record_batch_delivery import checked_batch_export

        policy = native_sse_response_policy(config)
        if policy and policy.identity:
            from ..pipeline._run import _comparison_scope
            from ..pipeline.ordered_sse import OrderedSse

            if retry_exporter is not None:
                raise ValueError("受信 SSE 不允许单项补导")
            with _lazy("Pipeline")(config) as pipeline:
                ledger = OrderedSse(config, pipeline.state, _comparison_scope(config))
                claim = ledger.require_unissued(run_id)
                with claim.hold():
                    result = pipeline._run_exports(run_id)
                    ledger.require_delivery()
                    return result
        outputs = config.section("outputs")
        plugins = config.section("plugins")
        configured_delivery = (
            outputs.get("exporter", "default") != "default" or outputs.get("plugin_exporters")
            or plugins.get("hook_options") or "validate-items" in (plugins.get("enabled_market_plugins") or ())
        )
        if configured_delivery or retry_exporter is not None:
            with _lazy("Pipeline")(config) as pipeline:
                latest = pipeline.state.latest_run() if run_id is None else None
                selected = run_id if run_id is not None else (latest or {}).get("run_id")
                if not selected:
                    raise ValueError("交付需要有记录的运行；请先运行采集任务或选择运行")
                checked_batch_export(config, pipeline.state, run_id if "plugin_batch" in config.section("extract") else selected)
                delivery = None
                if retry_exporter is None and config.section("download").get("verified_pdf_manifest", False):
                    from ..pipeline_ops.provenance import write_configured_pdf_source_manifest

                    delivery = write_configured_pdf_source_manifest(config, pipeline.state, run_id=selected)
                if retry_exporter is not None:
                    return pipeline._run_exports(selected, retry_exporter=retry_exporter)
                result = pipeline._run_exports(selected, force=True)
                if delivery is not None:
                    result["pdf_delivery"] = delivery
                return result
        with _lazy("session_lease")(config.workspace):
            check_existing_subscription(config)
            with StateStore(database) as state:
                from .verified_delivery import require_no_pending_delivery_custody

                require_no_pending_delivery_custody(config)
                if (
                    run_id is not None and config.source_kind == "file"
                    and outputs.get("retain_verified_previous") is True
                    and state.rows("""
                        SELECT 1 FROM runs WHERE run_id=? AND config_path=?
                            AND status='cancelled' AND finished_at IS NOT NULL
                            AND CASE WHEN json_valid(summary_json) THEN
                                json_extract(summary_json,'$.run_id')=run_id
                                AND json_extract(summary_json,'$.status')='cancelled'
                                AND json_extract(summary_json,'$.export.delivery_outcome.status')='not_published'
                                AND json_extract(summary_json,'$.export.delivery_outcome.reason')='cancelled'
                            ELSE 0 END
                    """, (run_id, str(config.path)))
                ):
                    raise ValueError("所选本机文件运行已取消且未发布；保留上一份交付，可另行查看工作记录")
                run_id = checked_batch_export(config, state, run_id)
                delivery = None
                if config.section("download").get("verified_pdf_manifest", False):
                    from ..pipeline_ops.provenance import write_configured_pdf_source_manifest
                    delivery = write_configured_pdf_source_manifest(config, state, run_id=run_id)
                result = _lazy("export_all")(config, state, run_id)
                if delivery is not None:
                    result["pdf_delivery"] = delivery
                return result

    def _plan(self) -> TaskPlan:
        config = self._ensure_config()
        return compile_task_plan(TaskIR.from_config(config.raw))

    @staticmethod
    def _require_runnable(plan: TaskPlan) -> None:
        if plan.conflicts:
            raise ValueError("；".join(plan.conflicts))

    def _control(self, action: str) -> dict[str, Any]:
        config = self._ensure_config()
        control = _lazy("RunControl")(config.workspace)
        result = {"pause": control.pause, "resume": control.resume, "stop": control.request_stop}[action]()
        self._emit("stage", action, result)
        return result

    def _emit(self, category: str, name: str, payload: dict[str, Any]) -> None:
        event = asdict(ApplicationEvent(category, name, utcnow(), payload))
        if self.event_sink:
            self.event_sink(event)

    @staticmethod
    def _binding_path(config: AppConfig) -> Path:
        return config.workspace / "plan-bindings.json"

    def _read_binding(self, config: AppConfig) -> dict[str, Any]:
        try:
            value = json.loads(self._binding_path(config).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return value if isinstance(value, dict) else {}

    def _write_binding(self, config: AppConfig, **values: Any) -> None:
        payload = {**self._read_binding(config), **values, "updated_at": utcnow()}
        atomic_write(self._binding_path(config), json.dumps(payload, ensure_ascii=False, indent=2).encode())


def _public_config(config: AppConfig) -> dict[str, Any]:
    return {"path": str(config.path), "root": str(config.root), "workspace": str(config.workspace), "project_name": config.project_name, "source_kind": config.source_kind}
