"""Read-only goal revision proposals bound to a paused run; never apply a plan."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any

from ..core.config import AppConfig
from ..fetching.page_probe import fetch_static_page
from ..pipeline_ops.plan_compiler import compile_task_plan, diff_plans, redact_plan_output
from ..pipeline_ops.task_ir import TaskIR
from ..runtime.run_control import RunControl
from ..security.egress import EgressBroker
from ..templates.capture import config_digest
from .revision_table import LiveTable, _live_field


def _preview_digest(value: object, what: str) -> str:
    """把预览绑定内容规范化后取 SHA-256，避免调用方传入口径不一致的摘要。"""
    try:
        raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                         allow_nan=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{what}摘要内容不可序列化") from exc
    return hashlib.sha256(raw).hexdigest()

def _seconds_between(started_at: Any, finished_at: Any) -> float | None:
    if not isinstance(started_at, str) or not isinstance(finished_at, str):
        return None
    try:
        started = datetime.fromisoformat(started_at)
        finished = datetime.fromisoformat(finished_at)
        return max(0.0, (finished - started).total_seconds())
    except ValueError:
        return None


def _impact_cost_estimate(
    conn: sqlite3.Connection, run_id: str, base: AppConfig, start: str, sections: set[str],
) -> dict[str, Any]:
    """基于上一轮观察到的响应耗时给成本区间，样本数可见，范围变化时不猜请求数。"""
    stats = conn.execute(
        "SELECT COUNT(*), COUNT(elapsed_seconds), COALESCE(SUM(elapsed_seconds), 0), "
        "COALESCE(MIN(elapsed_seconds), 0), COALESCE(MAX(elapsed_seconds), 0) "
        "FROM responses WHERE run_id=?", (run_id,),
    ).fetchone()
    timing = conn.execute("SELECT started_at, finished_at FROM runs WHERE run_id=?", (run_id,)).fetchone()
    observed_requests = int(stats[0] or 0)
    sample_count = int(stats[1] or 0)
    elapsed_sum = float(stats[2] or 0.0)
    elapsed_min = float(stats[3] or 0.0)
    elapsed_max = float(stats[4] or 0.0)
    total_seconds = _seconds_between(timing[0], timing[1]) if timing is not None else None
    scope_changed = bool(sections & {"source", "crawl"})
    same_scope = start == "review_full_scope" and not scope_changed
    if start != "review_full_scope":
        requests_low: float | int | None = 0
        requests_high: float | int | None = 0
        if total_seconds is None:
            seconds_low = seconds_estimate = seconds_high = None
        else:
            seconds_low, seconds_estimate = 0.0, None
            seconds_high = round(max(0.5, total_seconds), 3)
        note = "本地/交付/无变化路径不发起网络请求；耗时只给上一轮总时长上界，实跑后回填"
        method = "prior_run_wall_time_upper_bound"
    elif scope_changed:
        requests_low = requests_high = None
        seconds_low = seconds_estimate = seconds_high = None
        note = "源或范围改变会改变请求集合，旧响应样本不能直接外推请求数；须先重算范围"
        method = "unavailable_scope_changed"
    elif sample_count <= 0 or total_seconds is None:
        requests_low = requests_high = observed_requests
        seconds_low = seconds_estimate = seconds_high = None
        note = "上一轮没有可用的响应耗时样本，不能给耗时区间"
        method = "prior_run_observed_request_durations"
    else:
        concurrency_raw = base.section("crawl").get("concurrency", 1)
        concurrency = concurrency_raw if isinstance(concurrency_raw, int) and concurrency_raw >= 1 else 1
        average = elapsed_sum / sample_count
        fetch_wall = elapsed_sum / concurrency
        overhead = max(0.0, total_seconds - fetch_wall)
        requests_low = requests_high = observed_requests
        seconds_estimate = round(observed_requests * average / concurrency + overhead, 3)
        seconds_low = round(observed_requests * elapsed_min / concurrency + overhead * 0.5, 3)
        seconds_high = round(observed_requests * elapsed_max / concurrency + overhead * 1.5 + 1.0, 3)
        note = "区间来自上一轮真实响应耗时样本；同范围请求数假设下一轮命中相同集合，未验证"
        method = "prior_run_observed_request_durations"
    return {
        "basis": method, "start_from": start, "sample_count": sample_count,
        "observed_requests": observed_requests,
        "requests": {"low": requests_low, "high": requests_high},
        "seconds": {"low": seconds_low, "estimate": seconds_estimate, "high": seconds_high},
        "run_seconds": round(total_seconds, 3) if total_seconds is not None else None,
        "same_scope_assumed": same_scope, "scope_changed": scope_changed,
        "verified": False, "note": note,
    }



def preview_live_rule_change(
    table: LiveTable,
    rule: Callable[[str, Mapping[str, Any]], Mapping[str, Any] | None],
    *,
    rule_spec: object,
    input_spec: object,
    scope_spec: object,
    lock_spec: object,
    filters: Mapping[str, Any] | None = None,
    page_size: int = 500,
) -> dict[str, Any]:
    """对活表当前范围的每一行应用规则函数，产出绑定四类摘要的影响预览。

    规则函数返回新的完整字段对象；返回 ``None`` 表示该行不参与本次规则修改。
    预览只写预览令牌，不应用生产；范围扫描固定在水位快照上，扫描途中推进水位
    会使预览失效，避免把不同版本的行混进同一份影响集合。
    """
    if not callable(rule):
        raise ValueError("活表规则预览需要可调用规则")
    if type(page_size) is not int or not 1 <= page_size <= 500:
        raise ValueError("活表规则预览每页行数超出范围")
    if filters is not None and not isinstance(filters, Mapping):
        raise ValueError("活表规则预览筛选须为字段到值的对象")
    first = table.query(filters=filters, page_size=1)
    base = first["watermark"]
    total = first["total"]
    pages = (total + page_size - 1) // page_size
    changes: dict[str, dict[str, Any]] = {}
    scanned = 0
    for page in range(pages):
        result = table.query(as_of=base, filters=filters, page=page, page_size=page_size)
        if result["watermark"] != base:
            raise ValueError("活表在扫描期间发生变化，请重新获取规则预览")
        for row in result["rows"]:
            scanned += 1
            updated = rule(row["entity"], dict(row["fields"]))
            if updated is None:
                continue
            if not isinstance(updated, Mapping):
                raise ValueError("规则函数必须返回完整字段对象或 None")
            fields = dict(updated)
            if fields != row["fields"]:
                changes[row["entity"]] = fields
    if scanned != total:
        raise ValueError("活表规则预览未覆盖当前范围内全部行")
    if not changes:
        raise ValueError("规则预览没有实际变更")
    preview = table.preview(
        base, changes,
        rule_sha256=_preview_digest(rule_spec, "规则"),
        input_sha256=_preview_digest(input_spec, "输入"),
        scope_sha256=_preview_digest({"filters": dict(filters or {}), "spec": scope_spec}, "范围"),
        lock_sha256=_preview_digest(lock_spec, "锁定"),
    )
    return {**preview, "scanned": scanned, "scope_total": total,
            "scope_filters": dict(filters or {})}


def preview_selected_patch(
    table: LiveTable, selection: str, patches: Mapping[str, Mapping[str, Any]], *,
    approved: Iterable[str], field_scope: Sequence[str], lock_spec: object,
    input_spec: object, rule_spec: object = "live-field-patch-v1",
) -> dict[str, Any]:
    """只把冻结选区里获批且落在限定字段内的补丁做成预览；未获批项不进入补丁。"""
    if not isinstance(patches, Mapping) or not patches:
        raise ValueError("缺口补丁不能为空")
    if isinstance(approved, (str, bytes)):
        raise ValueError("获批缺口须为实体列表")
    try:
        approved_ids = set(approved)
    except TypeError as exc:
        raise ValueError("获批缺口须为实体列表") from exc
    if not approved_ids or not approved_ids <= set(patches):
        raise ValueError("获批缺口必须是补丁集合中的实体")
    if isinstance(field_scope, str) or not field_scope:
        raise ValueError("补丁字段范围不能为空")
    scoped = list(field_scope)
    if len(scoped) > 32 or len(set(scoped)) != len(scoped):
        raise ValueError("补丁字段范围无效或重复")
    if any(not isinstance(name, str) or not name for name in scoped):
        raise ValueError("补丁字段名无效")
    selected = table.resolve(selection)
    members = set(selected.get("ids", []))
    selected_rows = {row["entity"]: row["fields"] for row in selected.get("rows", [])}
    stamped = int(selected["watermark"])
    first = table.query(page_size=1)
    base = int(first["watermark"])
    changes: dict[str, dict[str, Any]] = {}
    for entity in sorted(approved_ids):
        if entity not in members or entity not in selected_rows:
            raise ValueError("补丁实体不在冻结选区")
        patch = patches[entity]
        if not isinstance(patch, Mapping) or not patch or set(patch) - set(scoped):
            raise ValueError("补丁为空或包含未选字段")
        history = table.history(entity)
        if not history:
            raise ValueError("补丁实体当前不存在")
        current = history[-1]["fields"]
        if current != selected_rows[entity]:
            raise ValueError("选中实体在冻结后已变化，请重新核对选区")
        merged = {**current, **dict(patch)}
        if merged != current:
            changes[entity] = merged
    if not changes:
        raise ValueError("获批补丁没有实际变更")
    if table.query(page_size=1)["watermark"] != base:
        raise ValueError("实时表在补丁预览期间发生变化")
    skipped = sorted(set(patches) - approved_ids)
    preview = table.preview(
        base, changes,
        rule_sha256=_preview_digest({"rule": rule_spec, "approved": sorted(approved_ids),
                                      "fields": sorted(scoped)}, "规则"),
        input_sha256=_preview_digest({"input": input_spec, "selection": selection,
                                      "patches": {key: dict(value) for key, value in changes.items()}}, "输入"),
        scope_sha256=_preview_digest({"selection": selection, "ids": list(selected.get("ids", [])),
                                      "fields": sorted(scoped)}, "范围"),
        lock_sha256=_preview_digest(lock_spec, "锁定"),
    )
    return {**preview, "selection_token": selection, "selection_watermark": stamped,
            "approved_count": len(approved_ids), "skipped_unapproved": skipped,
            "field_scope": sorted(scoped)}


def _entity_set(values: Iterable[str], what: str) -> set[str]:
    if isinstance(values, (str, bytes)):
        raise ValueError(f"{what}须为实体列表")
    try:
        items = set(values)
    except TypeError as exc:
        raise ValueError(f"{what}须为实体列表") from exc
    if any(not isinstance(item, str) or not item for item in items):
        raise ValueError(f"{what}包含无效实体")
    return items


def summarize_drop_evidence(
    base_ids: Iterable[str], candidate_ids: Iterable[str],
    causes: Mapping[str, Iterable[str]], *, selected_ids: Iterable[str] | None = None,
    detail_limit: int = 1000,
) -> dict[str, Any]:
    """把同一降幅按外部证据归类为实体贡献、混因和未解释；只做证据归类，不宣称因果。"""
    if not isinstance(causes, Mapping) or not causes:
        raise ValueError("降幅证据至少需要一类来源")
    if type(detail_limit) is not int or not 1 <= detail_limit <= 100000:
        raise ValueError("逐实体明细上限无效")
    base = _entity_set(base_ids, "降幅基准")
    candidate = _entity_set(candidate_ids, "降幅候选")
    cause_sets: dict[str, set[str]] = {}
    for name, ids in causes.items():
        if not isinstance(name, str) or not name.strip() or len(name) > 64:
            raise ValueError("降幅来源名称无效")
        cause_sets[name] = _entity_set(ids, f"来源证据{name}")
    selected = _entity_set(selected_ids, "冻结选区") if selected_ids is not None else None
    missing = base - candidate
    added = candidate - base
    presence = {name: len(ids & missing) for name, ids in cause_sets.items()}
    exclusive = {name: 0 for name in cause_sets}
    mixed = unexplained = 0
    for entity in missing:
        matched = [name for name, ids in cause_sets.items() if entity in ids]
        if len(matched) == 1:
            exclusive[matched[0]] += 1
        elif matched:
            mixed += 1
        else:
            unexplained += 1
    coverage = "complete" if unexplained == 0 else "partial"
    result: dict[str, Any] = {
        "base_count": len(base), "candidate_count": len(candidate), "net_drop": len(base) - len(candidate),
        "missing_count": len(missing), "added_count": len(added),
        "causes": {name: {"evidence_count": len(ids), "presence_count": presence[name],
                           "exclusive_count": exclusive[name]} for name, ids in cause_sets.items()},
        "mixed_count": mixed, "unexplained_count": unexplained,
        "covered_count": len(missing) - unexplained, "evidence_coverage": coverage,
        "evidence_outside_missing": {name: len(ids - missing) for name, ids in cause_sets.items()},
        "interpretation": "evidence_category_not_causality",
    }
    if selected is not None:
        selected_sorted = sorted(selected)
        shown = selected_sorted[:detail_limit]
        details = []
        selected_missing = selected & missing
        selected_exclusive = {name: 0 for name in cause_sets}
        selected_mixed = selected_unexplained = 0
        for entity in selected_missing:
            matched = [name for name, ids in cause_sets.items() if entity in ids]
            if len(matched) == 1:
                selected_exclusive[matched[0]] += 1
            elif matched:
                selected_mixed += 1
            else:
                selected_unexplained += 1
        for entity in shown:
            matched = sorted(name for name, ids in cause_sets.items() if entity in ids)
            if entity in candidate and entity in base:
                status = "present"
            elif entity in missing:
                status = matched[0] if len(matched) == 1 else ("mixed" if matched else "unexplained")
            elif entity in added:
                status = "added"
            else:
                status = "not_in_base"
            details.append({"entity": entity, "status": status, "evidence_causes": matched})
        result["selected"] = {
            "count": len(selected), "base_count": len(selected & base),
            "candidate_count": len(selected & candidate), "missing_count": len(selected_missing),
            "exclusive_counts": selected_exclusive, "mixed_count": selected_mixed,
            "unexplained_count": selected_unexplained, "details_truncated": len(selected_sorted) > len(shown),
            "details": details,
        }
    return result




def _classify(path: str) -> str:
    dotted = path + "."
    if dotted.startswith(("source.seeds.", "source.seeds[", "crawl.allow_domains.", "crawl.allow_domains[",
                          "egress.", "http.headers.", "http.allow_private_network.", "session.", "auth.",
                          "plugins.", "processors.", "ai.")):
        return "access_review"
    if dotted.startswith(("extract.", "quality.", "updates.identity_fields.", "updates.identity_fields[")):
        return "local_recompute_candidate"
    if dotted.startswith(("crawl.", "resources.", "tuning.")):
        return "remaining_budget_review"
    if dotted.startswith(("outputs.", "storage.", "updates.notifications.")):
        return "delivery_review"
    return "manual_review"


def preview_run_revision(base: AppConfig, proposed: AppConfig, run_id: str) -> dict[str, Any]:
    """Verify the recorded parent, current control generation, and a read-only queue snapshot."""
    if base.workspace != proposed.workspace or base.root != proposed.root:
        raise ValueError("改目标不能切换到另一个项目或工作区")
    if base.section("project").get("task_id") != proposed.section("project").get("task_id"):
        raise ValueError("改目标必须绑定同一任务")
    if base.trial or proposed.trial:
        raise ValueError("试跑不接受运行目标修订")
    control = RunControl(base.workspace)
    state = control.read()
    generation = state.get("generation")
    if state.get("paused") is not True or state.get("stop_requested") is True or not isinstance(generation, str):
        raise ValueError("运行未处于可预览的暂停世代")
    database = base.workspace.resolve() / "state.sqlite3"
    if database.resolve() != database:
        raise ValueError("状态库不是当前工作区的原件")
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=1.0)) as con:
        con.execute("BEGIN")
        row = con.execute(
            "SELECT r.config_path,r.status,c.payload_json FROM runs r JOIN stage_checkpoints c USING(run_id) "
            "WHERE r.run_id=? AND c.stage='setup' AND c.idempotency_key='setup' AND c.status='succeeded'",
            (run_id,),
        ).fetchone()
        if row is None or Path(row[0]).resolve() != base.path.resolve() or row[1] not in {"running", "paused"}:
            raise ValueError("无法确认当前活动运行及其原任务")
        setup = json.loads(row[2])
        if not isinstance(setup, dict) or setup.get("config_sha256") != config_digest(base):
            raise ValueError("原任务与运行启动时的配置不一致")
        if setup.get("control_generation") != generation:
            raise ValueError("预览运行不属于当前控制世代")
        inflight = con.execute("SELECT 1 FROM frontier WHERE status='in_progress' LIMIT 1").fetchone() is not None
        pause_id = state.get("pause_request_id")
        pause_receipt = con.execute(
            "SELECT payload_json FROM stage_checkpoints WHERE run_id=? AND stage='scheduler_pause' "
            "AND idempotency_key='coordinator' AND status='succeeded'", (run_id,),
        ).fetchone()
        acknowledged = (
            not inflight and row[1] == "paused" and isinstance(pause_id, str) and pause_receipt is not None
            and json.loads(pause_receipt[0]) == {
                "pause_request_id": pause_id, "control_generation": generation, "scope": "ordinary_coordinator",
            }
        )
        before = compile_task_plan(TaskIR.from_config(base.raw))
        after = compile_task_plan(TaskIR.from_config(proposed.raw))
        changes = []
        for item in diff_plans(before, after):
            if item["path"].startswith("config."):
                path = item["path"].removeprefix("config.")
                changes.append({**item, "path": path, "treatment": _classify(path)})
        if control.read() != state:
            raise ValueError("运行控制已变化，请重新获取预览")
        return redact_plan_output({
            "status": "revision_preview",
            "run_id": run_id,
            "control_generation": generation,
            "before_plan_sha256": before.plan_hash,
            "after_plan_sha256": after.plan_hash,
            "configuration_changed": config_digest(base) != config_digest(proposed),
            "changes": changes,
            "plan_conflicts": list(after.conflicts),
            "inflight_observed": inflight,
            "remaining_budget_verified": False,
            "reuse_verified": False,
            "safe_point_verified": acknowledged,
            "safe_point_scope": "ordinary_coordinator" if acknowledged else None,
            "new_access_approved": False,
            "applied": False,
        })


def preview_finished_impact(base: AppConfig, proposed: AppConfig, run_id: str) -> dict[str, Any]:
    """Find a conservative starting stage, not an automatic re-execution decision."""
    from ..core.utils import json_text
    from .delivery_bundle import _delivery_run

    identity = base.section("project").get("task_id")
    if not isinstance(identity, str) or not identity or identity != proposed.section("project").get("task_id"):
        raise ValueError("重算预估须明确绑定同一任务")
    if base.workspace != proposed.workspace or base.root != proposed.root or base.trial or proposed.trial:
        raise ValueError("重算预估不能切换工作区或使用试跑")
    database = base.workspace.resolve() / "state.sqlite3"
    if database.resolve(strict=True) != database:
        raise ValueError("状态库不是当前工作区的原件")

    with _delivery_run(database, run_id) as (conn, receipt):
        if receipt["status"] != "succeeded" or receipt["coverage"] == "partial":
            raise ValueError("重算预估需要非残缺的成功运行")
        row = conn.execute(
            """
            SELECT r.config_path, i.task_key, s.payload_json FROM runs r
            JOIN run_identities i USING(run_id) JOIN stage_checkpoints s USING(run_id)
            WHERE r.run_id=? AND s.stage='setup' AND s.idempotency_key='setup' AND s.status='succeeded'
            """, (run_id,),
        ).fetchone()
        old_digest, new_digest = config_digest(base), config_digest(proposed)
        if (not row or row[0] != str(base.path) or row[1] != "id:" + identity
                or json.loads(row[2]).get("config_sha256") != old_digest):
            raise ValueError("原任务不匹配本次运行的成功启动回执")

        old_raw, new_raw = base.raw, proposed.raw
        sections = {name for name in old_raw.keys() | new_raw.keys()
                    if name not in old_raw or name not in new_raw or json_text(old_raw[name]) != json_text(new_raw[name])}
        links = None
        start, changed_fields, source_scope = "review_full_scope", [], None
        if not sections and old_digest == new_digest:
            start = "no_configuration_change"
        elif sections == {"outputs"}:
            old, new = base.section("outputs"), proposed.section("outputs")
            formats = {"csv", "jsonl", "xlsx", "parquet", "duckdb"}
            names = {name for name in old.keys() | new.keys()
                     if name not in old or name not in new or json_text(old[name]) != json_text(new[name])}
            if names and names <= formats and all(type(new.get(name)) is bool for name in names):
                start = "delivery"
        elif sections == {"extract"}:
            old, new = base.section("extract"), proposed.section("extract")
            old_fields, new_fields = old.get("fields", {}), new.get("fields", {})
            if (old.get("mode") == new.get("mode") == "json" and not (old.get("parser") or old.get("extractor"))
                    and isinstance(old_fields, dict) and isinstance(new_fields, dict)
                    and json_text({k: v for k, v in old.items() if k != "fields"})
                    == json_text({k: v for k, v in new.items() if k != "fields"})):
                changed_fields = sorted(name for name in old_fields.keys() | new_fields.keys()
                                        if name not in old_fields or name not in new_fields
                                        or json_text(old_fields[name]) != json_text(new_fields[name]))
                identity_fields = base.section("updates").get("identity_fields", [])
                if changed_fields and not (set(changed_fields) & set(identity_fields)):
                    bounded = conn.execute(
                        "SELECT request_fingerprint FROM records WHERE run_id=? LIMIT 10001", (run_id,),
                    ).fetchall()
                    seen = bounded[:10000]
                    start = "verify_source_before_projection"
                    source_scope = {"distinct_seen": len({value[0] for value in seen if value[0]}),
                                    "records_seen": len(seen), "scan_truncated": len(bounded) > len(seen)}
                    if base.source_kind == "file":
                        from .finished_source_links import local_request_links_match

                        matches = bool(old_fields and new_fields) and local_request_links_match(
                            conn, run_id, base, proposed, changed_fields, len(seen), len(bounded) > len(seen),
                        )
                        links = "consistent_receipts" if matches else "review_required"
                        if not matches:
                            start = "review_full_scope"
        cost_estimate = _impact_cost_estimate(conn, run_id, base, start, sections)

    dependency_scope: dict[str, Any] | None = None
    if changed_fields or sections:
        try:
            from ..quality.delivery_privacy import delivery_privacy
            from .record_dependencies import dependency_impact, record_dependency_report

            report = record_dependency_report(base.workspace, run_id, privacy=delivery_privacy(base), config=base)
            raw_graph = report.get("dependency_graph")
            graph: dict[str, Any] = raw_graph if isinstance(raw_graph, dict) else {}
            raw_nodes = graph.get("nodes")
            field_nodes = [str(item.get("id")) for item in (raw_nodes if isinstance(raw_nodes, list) else [])
                           if isinstance(item, dict) and item.get("kind") == "field" and item.get("field") in set(changed_fields)]
            if field_nodes:
                impact = dependency_impact(report, field_nodes)
            else:
                impact = {"impacted_nodes": [], "impacted_records": [], "requires_full_recompute": True,
                          "unknown_changed_nodes": list(changed_fields),
                          "recompute_scope": report.get("recompute_scope")}
            safe_impact = {key: value for key, value in impact.items() if key != "authorization_checked"}
            raw_scope = safe_impact.pop("recompute_scope", None)
            if isinstance(raw_scope, dict):
                safe_impact["recompute_scope"] = {k: v for k, v in raw_scope.items() if k != "authorization_checked"}
                safe_impact["recompute_scope"]["auth_verified"] = False
            dependency_scope = {
                "index_complete": report.get("status") == "complete"
                and report.get("dependency_index", {}).get("matches_rebuild") is True,
                "index_matches_rebuild": report.get("dependency_index", {}).get("matches_rebuild") is True,
                "auth_verified": False,
                "impact": {**safe_impact,
                           "auth_verified": False,
                           "requires_full_recompute": bool(impact.get("requires_full_recompute")
                                                           or sections - {"extract"})},
            }
        except (OSError, ValueError, KeyError, TypeError):
            dependency_scope = None
    return redact_plan_output({
        "status": "finished_impact_preview", "run_id": run_id, "start_from": start,
        "changed_sections": sorted(sections), "changed_fields": changed_fields, "source_scope": source_scope,
        **({"local_request_links": links} if links else {}),
        **({"dependency_scope": dependency_scope} if dependency_scope is not None else {}),
        "cost_estimate": cost_estimate,
        "reuse_verified": False, "dependency_index_complete": False,
        "network_requests": 0, "applied": False,
        "note": "原件清单尚未验真；涉及去重、连接、聚合或未知边时须扩大核对，不凭这份预估复用或发布。",
    })


def fetch_approved_gap_evidence(
    config: AppConfig, gaps: Mapping[str, str], *, approved: Iterable[str],
    extract: Callable[[Any], str], existing: Mapping[str, Any] | None = None,
    cancel: Callable[[], bool] = lambda: False, egress: Any | None = None,
) -> dict[str, Any]:
    """只访问获批缺口 URL 并抽取值；复用统一出口/robots 页面探测，失败或取消后不完整返回。"""
    if not isinstance(gaps, Mapping) or not gaps:
        raise ValueError("缺口在线来源清单不能为空")
    for entity, url in gaps.items():
        if not isinstance(entity, str) or not entity:
            raise ValueError("缺口在线来源的实体标识无效")
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            raise ValueError("缺口在线来源URL无效")
    if not callable(extract):
        raise ValueError("缺口在线来源需要抽取函数")
    if existing is not None and not isinstance(existing, Mapping):
        raise ValueError("已有缺口值须为实体到值的对象")
    if isinstance(approved, (str, bytes)):
        raise ValueError("获批缺口须为实体列表")
    try:
        approved_ids = set(approved)
    except TypeError as exc:
        raise ValueError("获批缺口须为实体列表") from exc
    if not approved_ids:
        raise ValueError("尚未批准任何缺口")
    if not approved_ids <= set(gaps):
        raise ValueError("获批缺口必须来自缺口在线来源清单")
    existing_values = dict(existing or {})
    broker = egress if egress is not None else EgressBroker(config)
    values: dict[str, dict[str, Any]] = {}
    errors: dict[str, dict[str, str]] = {}
    already_have: list[str] = []
    page_requests = 0
    status = "complete"
    for entity in sorted(approved_ids):
        if cancel():
            status = "cancelled"
            break
        if entity in existing_values:
            already_have.append(entity)
            continue
        page_requests += 1
        try:
            page = fetch_static_page(gaps[entity], config=config, egress=broker)
            value = extract(page)
            if not isinstance(value, str) or not value.strip():
                raise ValueError("缺口抽取值为空")
        except Exception as exc:  # 访问、robots、预算或抽取失败均停止，不再消耗后续请求
            errors[entity] = {"error_type": type(exc).__name__}
            status = "failed"
            break
        status_code = getattr(page, "status", None)
        values[entity] = {"value": value,
                          "status": status_code if isinstance(status_code, int) else None}
    processed = set(already_have) | set(values)
    return {
        "status": status, "complete": status == "complete" and processed == approved_ids,
        "approved_count": len(approved_ids), "skipped_unapproved": sorted(set(gaps) - approved_ids),
        "already_have": sorted(already_have), "page_requests": page_requests,
        "values": values, "errors": errors, "applied": False,
        "note": "只访问获批缺口；robots、域、预算与单页超时由统一出口和页面探测执行；页面访问次数不含探测器内部的 robots/重试",
    }


def _year_value(value: Any) -> int | None:
    if type(value) is int:
        return value
    if isinstance(value, str):
        text = value.strip()
        if text and text.lstrip("-").isdigit():
            try:
                return int(text)
            except ValueError:
                return None
    return None


def summarize_target_coverage(
    table: LiveTable, *, year_field: str, year_min: int, year_max: int,
    category_field: str, categories: Sequence[str], include_unknown_year: bool = False,
    as_of: int | None = None, page_size: int = 500,
) -> dict[str, Any]:
    """按目标年代与类别词表在同一水深快照上统计覆盖和缺口；未知年代按显式策略处理。"""
    year_name = _live_field(year_field)
    category_name = _live_field(category_field)
    if type(year_min) is not int or type(year_max) is not int or year_min > year_max:
        raise ValueError("目标年代区间无效")
    if isinstance(categories, str) or not categories:
        raise ValueError("目标类别词表不能为空")
    required: list[str] = []
    for item in categories:
        if not isinstance(item, str) or not item:
            raise ValueError("目标类别名称无效")
        if item in required:
            raise ValueError("目标类别重复")
        required.append(item)
    if len(required) > 1024:
        raise ValueError("目标类别数量过多")
    if type(include_unknown_year) is not bool:
        raise ValueError("未知年代策略须为布尔值")
    if type(page_size) is not int or not 1 <= page_size <= 500:
        raise ValueError("目标覆盖每页行数超出范围")
    first = table.query(as_of=as_of, page_size=1)
    base, selected = int(first["watermark"]), int(first["as_of"])
    total = int(first["total"])
    pages = (total + page_size - 1) // page_size
    counts = {name: 0 for name in required}
    other: dict[str, int] = {}
    eligible = unknown_year = excluded_year = unknown_category = 0
    for page in range(pages):
        result = table.query(as_of=selected, page=page, page_size=page_size)
        for row in result["rows"]:
            fields = row["fields"]
            year = _year_value(fields.get(year_name))
            if year is None:
                unknown_year += 1
                if not include_unknown_year:
                    continue
            elif not year_min <= year <= year_max:
                excluded_year += 1
                continue
            eligible += 1
            category = fields.get(category_name)
            if not isinstance(category, str) or not category:
                unknown_category += 1
            elif category in counts:
                counts[category] += 1
            else:
                other[category] = other.get(category, 0) + 1
    if table.query(page_size=1)["watermark"] != base:
        raise ValueError("实时表在目标覆盖核对期间发生变化")
    digest = _preview_digest({"year_field": year_name, "year_min": year_min, "year_max": year_max,
                              "category_field": category_name, "categories": required,
                              "include_unknown_year": include_unknown_year}, "目标口径")
    return {
        "watermark": base, "as_of": selected, "scope_digest": digest,
        "year_field": year_name, "year_min": year_min, "year_max": year_max,
        "include_unknown_year": include_unknown_year, "category_field": category_name,
        "eligible_count": eligible, "unknown_year_count": unknown_year,
        "excluded_year_count": excluded_year, "unknown_category_count": unknown_category,
        "categories_required": counts, "missing_categories": [name for name, count in counts.items() if count == 0],
        "other_categories": dict(sorted(other.items())),
    }


def _target_spec(value: Mapping[str, Any], what: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{what}目标口径须为对象")
    required = {"year_field", "year_min", "year_max", "category_field", "categories"}
    allowed = required | {"include_unknown_year"}
    if not required <= set(value) or set(value) - allowed:
        raise ValueError(f"{what}目标口径字段无效")
    categories = value.get("categories")
    if isinstance(categories, str) or not categories:
        raise ValueError("目标类别词表不能为空")
    return {
        "year_field": value.get("year_field"), "year_min": value.get("year_min"),
        "year_max": value.get("year_max"), "category_field": value.get("category_field"),
        "categories": list(categories), "include_unknown_year": value.get("include_unknown_year", False),
    }


def preview_target_revision(
    table: LiveTable, *, old_target: Mapping[str, Any], new_target: Mapping[str, Any],
    as_of: int | None = None,
) -> dict[str, Any]:
    """在同一水深快照比较旧/新目标口径，只报告补缺计划，不写生产。"""
    old_spec = _target_spec(old_target, "旧")
    new_spec = _target_spec(new_target, "新")
    old = summarize_target_coverage(table, **old_spec, as_of=as_of)
    new = summarize_target_coverage(table, **new_spec, as_of=old["as_of"])
    if old["as_of"] != new["as_of"]:
        raise ValueError("目标修订预览快照不一致")
    old_required = set(old["categories_required"])
    new_required = set(new["categories_required"])
    old_missing = set(old["missing_categories"])
    new_missing = set(new["missing_categories"])
    newly_required = sorted(new_required - old_required)
    return {
        "status": "target_revision_preview", "changed": old["scope_digest"] != new["scope_digest"],
        "snapshot_as_of": old["as_of"], "old": old, "new": new,
        "newly_required": newly_required,
        "missing_categories": sorted(new_missing),
        "newly_missing": sorted(new_missing & (new_required - old_required)),
        "carried_missing": sorted(new_missing & old_missing),
        "resolved_missing": sorted(old_missing - new_missing),
        "applied": False,
        "note": "同一水深快照的新旧口径比较；只给出仍需补的类别，不自动采集或写入",
    }


def plan_target_gap_fetch(
    table: LiveTable, *, old_target: Mapping[str, Any], new_target: Mapping[str, Any],
    sources: Mapping[str, str], approved: Iterable[str], budget: int, as_of: int | None = None,
) -> dict[str, Any]:
    """只为新目标下的类别缺口制定获批访问计划；不访问、不写入，超预算不出可执行清单。"""
    if not isinstance(sources, Mapping):
        raise ValueError("类别缺口来源须为类别到URL的对象")
    for name, url in sources.items():
        if not isinstance(name, str) or not name:
            raise ValueError("类别缺口来源的名称无效")
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            raise ValueError("类别缺口来源URL无效")
    if isinstance(approved, (str, bytes)):
        raise ValueError("获批类别须为列表")
    try:
        approved_ids = set(approved)
    except TypeError as exc:
        raise ValueError("获批类别须为列表") from exc
    if type(budget) is not int or budget < 0:
        raise ValueError("缺口续查预算须为非负整数")
    report = preview_target_revision(table, old_target=old_target, new_target=new_target, as_of=as_of)
    missing = set(report["missing_categories"])
    if not approved_ids <= missing:
        raise ValueError("批准只能针对新目标下仍缺的类别")
    source_names = set(sources)
    fetch_categories = sorted(approved_ids & source_names)
    approved_without_source = sorted(approved_ids - source_names)
    within_budget = len(fetch_categories) <= budget
    complete = within_budget and not approved_without_source and approved_ids == missing
    gaps = {name: sources[name] for name in fetch_categories} if within_budget else {}
    return {
        "status": "target_gap_fetch_plan", "applied": False,
        "target_changed": report["changed"], "snapshot_as_of": report["snapshot_as_of"],
        "target_scope_digest": report["new"]["scope_digest"],
        "missing_categories": sorted(missing), "approved_missing": sorted(approved_ids),
        "missing_without_approval": sorted(missing - approved_ids),
        "missing_without_source": sorted(missing - source_names),
        "approved_without_source": approved_without_source,
        "requests_planned": len(fetch_categories), "budget": budget, "within_budget": within_budget,
        "gaps": gaps, "ready_to_fetch": bool(fetch_categories) and within_budget and not approved_without_source,
        "complete_plan": complete,
        "note": "仅依据新目标仍缺类别制定续查计划；未批准、无来源或超预算时不会给出可执行清单",
    }


def recheck_selected_rows(
    table: LiveTable, selection: str, *, field: str, sources: Mapping[str, str],
    approved: Iterable[str], config: AppConfig, extract: Callable[[Any], str],
    cancel: Callable[[], bool] = lambda: False, egress: Any | None = None,
) -> dict[str, Any]:
    """对冻结选区逐实体复核已批准的来源，只报告变化，不写生产或改变选区。"""
    field_name = _live_field(field)
    if not isinstance(sources, Mapping):
        raise ValueError("复核来源须为实体到URL的对象")
    for entity, url in sources.items():
        if not isinstance(entity, str) or not entity:
            raise ValueError("复核来源的实体标识无效")
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            raise ValueError("复核来源URL无效")
    if isinstance(approved, (str, bytes)):
        raise ValueError("获批复核项须为实体列表")
    try:
        approved_ids = set(approved)
    except TypeError as exc:
        raise ValueError("获批复核项须为实体列表") from exc
    if not approved_ids:
        raise ValueError("尚未批准任何复核项")
    frozen = table.resolve(selection)
    members = set(frozen.get("ids", []))
    if not approved_ids <= members:
        raise ValueError("复核项必须来自冻结选区")
    rows = {row["entity"]: row["fields"] for row in frozen.get("rows", [])}
    fetchable = sorted(approved_ids & set(sources))
    without_source = sorted(approved_ids - set(sources))
    fetched: dict[str, Any] = {
        "status": "complete", "complete": True, "page_requests": 0,
        "values": {}, "errors": {},
    }
    if fetchable:
        fetched = fetch_approved_gap_evidence(
            config, {entity: sources[entity] for entity in fetchable}, approved=fetchable,
            extract=extract, cancel=cancel, egress=egress,
        )
    before = table.digest()
    changed: list[dict[str, Any]] = []
    unchanged: list[str] = []
    missing_old: list[str] = []
    failed: list[str] = sorted(set(fetched.get("errors", {})))
    values = fetched.get("values", {})
    for entity in fetchable:
        if entity in failed or entity not in values:
            if entity not in failed:
                failed.append(entity)
            continue
        old_fields = rows.get(entity, {})
        new_value = values[entity].get("value") if isinstance(values[entity], Mapping) else None
        if field_name not in old_fields or old_fields.get(field_name) is None:
            missing_old.append(entity)
        elif old_fields.get(field_name) == new_value:
            unchanged.append(entity)
        else:
            changed.append({"entity": entity, "before": old_fields.get(field_name), "after": new_value})
    after = table.digest()
    complete = bool(fetched.get("complete")) and not without_source and not failed and before == after
    return {
        "status": "selection_recheck" if complete else "selection_recheck_partial",
        "selection_token": selection, "selection_watermark": frozen.get("watermark"),
        "field": field_name, "approved_count": len(approved_ids),
        "page_requests": fetched.get("page_requests", 0), "fetched_count": len(values),
        "unchanged": sorted(unchanged), "changed": changed, "missing_old": sorted(missing_old),
        "without_source": without_source, "failed": sorted(set(failed)),
        "complete": complete, "applied": False, "production_unchanged": before == after,
        "note": "只复核获批且冻结选区内的来源；未批准/无来源/失败项不冒充已复核，不写生产",
    }
