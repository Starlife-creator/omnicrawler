"""Read-only stage explanations bound to the saved task and trial identity."""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from ..core.config import AppConfig
from ..core.extraction_diagnostic import empty_extraction_diagnostic
from ..core.utils import parse_iso_utc
from ..pipeline_ops.plan_compiler import read_execution_plan
from ..pipeline_ops.plan_execution import read_executed_nodes
from ..templates.capture import config_digest


def describe(config: AppConfig, *, run_id: str = "") -> dict[str, Any]:
    source, extract = config.section("source"), config.section("extract")
    stages: list[dict[str, Any]] = []
    def add(identity: str, title: str, detail: str, check: str) -> None:
        stages.append({"id": identity, "title": title, "detail": detail, "check": check})
    add("ingest", "输入与范围", f"来源类型：{config.source_kind}；种子：{len(source.get('seeds', []))}", "核对访问域、页数和预算；运行计划不会访问网页。")
    if config.section("session").get("persist_cookies") or source.get("auth_check"):
        add("session", "登录会话", "使用本地会话引用；不展示 Cookie 或请求头。", "会话过期后停止、更新登录、重建执行资源，再恢复原任务。")
    if config.source_kind == "browser":
        for index, action in enumerate(config.section("browser").get("actions", []), 1):
            add(f"action-{index}", f"浏览器操作 {index}", f"动作：{action.get('action', 'unknown')}", "使用网页操作录制检查此步骤；输入值和凭据不显示在诊断中。")
    pagination = source.get("pagination") or {}
    if pagination:
        add("pagination", "分页与游标", f"分页：{pagination.get('type', 'cursor' if pagination.get('next_path') else '未启用')}", "试跑覆盖下一页；核对循环终止、页间重复及累计条目。")
    add("fetch", "抓取与详情发现", f"深度上限：{config.section('crawl').get('max_depth', 3)}；并发上限受资源档位约束。", "检查详情来源和升级原因；失败可在恢复页选择性重试。")
    add("extract", "字段提取与复核", f"提取模式：{extract.get('mode', 'auto')}；字段：{', '.join(extract.get('fields', {}))}", "用可视化选字段检查样例与证据；低置信字段在复核台处理。")
    if config.section("download").get("enabled"):
        add("download", "附件下载", "按声明扩展名下载；原文件与交付清单保留。", "核对链接、来源、文件哈希和累计成果；只重试所选失败附件。")
    if config.section("processors").get("pdf", {}).get("enabled"):
        add("pdf", "PDF 与 OCR", "使用任务声明的 PDF 处理设置。", "检查遗漏扫描页、字段置信度与原文页；不能把空文本当完整成果。")
    add("export", "交付与导出", "启用格式：" + ", ".join(key for key in ("jsonl", "csv", "xlsx") if config.section("outputs").get(key)), "重新打开交付文件核对字段、条目和累计结果。")
    trial: dict[str, Any] = {"state": "missing", "historical_reference_only": True}
    path = config.workspace / "preflight_acceptance.json"
    if path.is_file():
        try:
            with path.open("rb") as handle:
                payload = handle.read(1024**2 + 1)
            if len(payload) > 1024**2:
                raise ValueError("oversized trial")
            proof = json.loads(payload)
            matched = proof.get("config_sha256") == config_digest(config)
            complete = (proof.get("summary", {}).get("status") == "succeeded" and bool(proof.get("samples"))
                        and proof.get("decision", "legacy") in {"legacy", "matched", "confirmed_empty"})
            trial["decision"] = proof.get("decision", "legacy")
            trial.update(state="matching_history" if matched and complete else "stale_or_incomplete", captured_at=proof.get("captured_at", ""))
        except (ValueError, OSError, AttributeError):
            trial["state"] = "invalid"
    runtime = read_runtime(config, run_id=run_id)
    observed = {item["stage"]: item for item in runtime.get("stages", [])}
    for step in stages:
        item = observed.get(step["id"])
        step["runtime_status"] = item["status"] if item else "not_observed"
        step["runtime_detail"] = item or {}
        if item and (counts := item.get("extraction_summary")):
            step["check"] = (
                f"本次已观察 {counts['observed_steps']} 个提取步骤：有记录 {counts['with_records']}，"
                f"确认空列表 {counts['confirmed_empty']}，插件空 {counts.get('plugin_empty', 0)}，"
                f"筛选空 {counts.get('filtered_empty', 0)}，未匹配 {counts['no_match']}，失败 {counts['failed']}，"
                f"进行中 {counts['running']}，证据不足 {counts['unknown']}。"
                "未匹配不等于列表为空，步骤数不代表交付条数。" + step["check"]
            )
    return {"status": "workflow_described", "stages": stages, "trial": trial, "runtime": runtime,
            "note": "阶段说明表示配置，不代表每一步已通过；历史试跑不批准新任务。"}


# Extraction checkpoints are small scalar receipts. Oversized or damaged ones
# still count as observations but must not turn into a claim about the source.
_STEP_PAYLOAD = (
    "CASE WHEN stage <> 'extract' OR length(CAST(payload_json AS BLOB)) <= 65536 "
    "THEN CAST(payload_json AS BLOB) END AS payload_json"
)
_SETUP_PAYLOAD_LIMIT = 1024**2


def _step_payload(raw: bytes | None) -> dict[str, Any]:
    try:
        value = json.loads(raw) if raw else None
    except (ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _extraction_evidence(status: str, payload: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Classify one step, sharing the same validation for counts and preview."""
    if status in {"failed", "running"}:
        return status, {}
    records = payload.get("records")
    if status not in {"succeeded", "completed"} or type(records) is not int or records < 0:
        return "unknown", {}
    if records > 0 and "collection_state" not in payload and "extraction_diagnostic" not in payload:
        return "with_records", {}
    if records == 0:
        state = payload.get("collection_state")
        if state == "confirmed_empty" and "extraction_diagnostic" not in payload:
            return state, {"collection_state": state}
        if state == "plugin_empty":
            return state, {"collection_state": state}
        if state == "filtered_empty":
            return state, {"collection_state": state}
        if state == "no_match":
            try:
                diagnostic = empty_extraction_diagnostic(payload.get("extraction_diagnostic"))
            except ValueError:
                return "unknown", {}
            return state, {"collection_state": state, "extraction_diagnostic": diagnostic}
    return "unknown", {}


def _extraction_summary(connection: sqlite3.Connection, run_id: str) -> dict[str, Any]:
    """Stream only this run's observed extract steps, not the truncated UI sample."""
    counts = dict.fromkeys(("with_records", "confirmed_empty", "plugin_empty", "filtered_empty",
                           "no_match", "failed", "running", "unknown"), 0)
    reasons: dict[str, int] = {}
    rows = connection.execute(
        f"SELECT status,{_STEP_PAYLOAD} FROM stage_checkpoints "
        "WHERE run_id=? AND stage='extract' AND idempotency_key LIKE 'step:%'", (run_id,))
    for row in rows:
        outcome, evidence = _extraction_evidence(row["status"], _step_payload(row["payload_json"]))
        counts[outcome] += 1
        if outcome == "no_match":
            reason = evidence["extraction_diagnostic"]["reason"]
            reasons[reason] = reasons.get(reason, 0) + 1
    return {"observed_steps": sum(counts.values()), **counts, "no_match_reasons": dict(sorted(reasons.items()))}


def _step_status_summary(connection: sqlite3.Connection, run_id: str) -> dict[str, dict[str, int]]:
    """Count every observed step by stage/status, even past the bounded preview."""
    cursor = connection.execute(
        "SELECT stage,status,COUNT(*) AS total FROM stage_checkpoints "
        "WHERE run_id=? AND idempotency_key LIKE 'step:%' GROUP BY stage,status", (run_id,))
    rows = cursor.fetchall()
    summary: dict[str, dict[str, int]] = {}
    for row in rows:
        try:
            total = int(row["total"])
        except (KeyError, TypeError, ValueError):
            total = int(row["observations"]) if "observations" in row.keys() else 1
        summary.setdefault(str(row["stage"]), {})[str(row["status"])] = total
    return summary


def read_runtime(config: AppConfig, *, run_id: str = "") -> dict[str, Any]:
    """Read one task's actual checkpoints without migration or network access."""
    database = config.workspace / "state.sqlite3"
    if not database.is_file():
        return {"state": "not_started", "stages": []}
    connection = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("BEGIN")
        has_identity = connection.execute("SELECT 1 FROM sqlite_master WHERE name='run_identities'").fetchone()
        task_id = str(config.section("project").get("task_id", ""))
        if task_id and has_identity:
            query = "SELECT r.* FROM runs r JOIN run_identities i ON i.run_id=r.run_id WHERE i.task_key=?"
            params = ["id:" + task_id]
        else:
            query = "SELECT r.* FROM runs r WHERE r.project_name=? AND r.config_path=?"
            params = [config.project_name, str(config.path)]
        if run_id:
            query += " AND r.run_id=?"
            params.append(run_id)
        query += " ORDER BY r.started_at DESC,r.rowid DESC LIMIT 1"
        row = connection.execute(query, params).fetchone()
        if row is None:
            if run_id:
                raise ValueError("运行不属于当前任务或不存在")
            return {"state": "not_started", "stages": []}
        identity = row["run_id"]
        checkpoints = connection.execute(
            "SELECT stage,status,COUNT(*) AS observations,"
            "MIN(MIN(updated_at)) OVER (PARTITION BY stage) AS first_observed_at,"
            "MAX(MAX(updated_at)) OVER (PARTITION BY stage) AS last_observed_at "
            "FROM stage_checkpoints WHERE run_id=? GROUP BY stage,status ORDER BY MIN(updated_at)", (identity,)).fetchall()
        errors = connection.execute("SELECT stage,error_type,COUNT(*) AS total FROM errors WHERE run_id=? GROUP BY stage,error_type", (identity,)).fetchall()
        step_status_counts = _step_status_summary(connection, identity)
        step_rows = connection.execute(
            f"SELECT stage,status,{_STEP_PAYLOAD} FROM stage_checkpoints WHERE run_id=? AND idempotency_key LIKE 'step:%' "
            "ORDER BY updated_at,idempotency_key LIMIT 501", (identity,)).fetchall()
        steps = []
        for observed in step_rows[:500]:
            payload = _step_payload(observed["payload_json"])
            allowed: dict[str, Any] = {key: payload[key] for key in (
                "step_id", "parent_id", "started_at", "finished_at", "duration_seconds",
                "error_type", "records", "files", "output_bytes", "response_bytes", "http_status", "discovered", "rejected",
                "input_content_sha256", "input_material",
                "index", "attempt", "engine", "action", "omitted",
                "pagination_kind", "pages_seen", "cursor_sha256", "next_cursor_sha256",
                "stop_reason", "enqueued", "duplicates",
            ) if key in payload}
            if (observed["stage"] == "fetch" and observed["status"] == "succeeded"
                    and payload.get("browser_egress_budget_blocked") is True):
                allowed["browser_egress_budget_blocked"] = True
            if observed["stage"] == "extract":
                if type(allowed.get("records")) is not int or allowed["records"] < 0:
                    allowed.pop("records", None)
                _, evidence = _extraction_evidence(observed["status"], payload)
                allowed.update(evidence)
            steps.append({"stage": observed["stage"], "status": observed["status"], **allowed})
        grouped: dict[str, dict[str, Any]] = {}
        for checkpoint in checkpoints:
            stage = checkpoint["stage"]
            item = grouped.setdefault(stage, {"stage": stage, "status": checkpoint["status"], "observations": 0,
                                             "error_types": {}, "duration_seconds": None,
                                             "first_observed_at": checkpoint["first_observed_at"],
                                             "last_observed_at": checkpoint["last_observed_at"]})
            item["observations"] += checkpoint["observations"]
            status = checkpoint["status"]
            # Keep a known failure visible while another observed step is still running.
            if status not in {"completed", "succeeded"} and (item["status"], status) != ("failed", "running"):
                item["status"] = status
        for error in errors:
            item = grouped.setdefault(error["stage"], {"stage": error["stage"], "observations": 0,
                                                       "error_types": {}, "duration_seconds": None})
            item["status"] = "failed"
            item["error_types"][error["error_type"]] = error["total"]
        if "extract" in grouped:
            summary = _extraction_summary(connection, identity)
            if summary["observed_steps"]:
                grouped["extract"]["extraction_summary"] = summary
        for item in grouped.values():
            item["steps"] = [step for step in steps if step["stage"] == item["stage"]]
            item["steps_truncated"] = len(step_rows) > 500
            # The preview above is capped at 500 steps. These totals are streamed
            # from the complete run so a long run never makes the visible sample
            # look like its denominator.
            item["step_status_counts"] = step_status_counts.get(item["stage"], {})
        # A damaged setup receipt must not hide the observed stages or deny reasons.
        # Bound bytes in SQLite before handing the payload to the shared decoder.
        setup = connection.execute(
            "SELECT CASE WHEN length(CAST(payload_json AS BLOB)) <= ? THEN CAST(payload_json AS BLOB) END "
            "FROM stage_checkpoints WHERE run_id=? AND stage='setup' AND idempotency_key='setup'",
            (_SETUP_PAYLOAD_LIMIT, identity),
        ).fetchone()
        setup_payload = _step_payload(setup[0]) if setup is not None else {}
        digest = setup_payload.get("config_sha256")
        setup_evidence = "missing" if setup is None else "unavailable"
        config_match = "unknown"
        if isinstance(digest, str) and len(digest) == 64 and all(c in "0123456789abcdef" for c in digest):
            setup_evidence = "config_digest_recorded"
            config_match = "matching" if digest == config_digest(config) else "stale"
        execution = read_execution_plan(setup_payload.get("execution_plan"))
        if execution.get("nodes"):
            execution["executed_nodes"] = read_executed_nodes(
                connection, identity, execution.get("plan_hash"),
            )
        duration = None
        if row["finished_at"]:
            # ★ 2026-12-04 修：这里原来直接 `fromisoformat` 两个列再相减。
            #   `runs.started_at` / `finished_at` 是 SQLite 里的**持久化面**——
            #   旧版本、迁移、手工修库都可能留下**不带时区**的值。两个值只要一个
            #   naive、一个 aware 就抛 TypeError，而这里只接 ValueError ⇒ 异常会
            #   冲出 `describe()`（外层只接 sqlite3.Error），把整个诊断面板变成
            #   一次崩溃。判据与 `change_detector` / `record_notification_policy`
            #   同源：持久化时间戳先过 `parse_iso_utc`（naive 按 UTC 解释）。
            started = parse_iso_utc(row["started_at"])
            finished = parse_iso_utc(row["finished_at"])
            if started is not None and finished is not None:
                duration = (finished - started).total_seconds()
        try:
            row_keys = row.keys() if hasattr(row, "keys") else ()
            summary_json = row["summary_json"] if "summary_json" in row_keys else None
            summary = json.loads(summary_json) if summary_json else {}
        except (TypeError, ValueError):
            summary = {}
        export_summary = summary.get("export") if isinstance(summary, dict) else None
        delivery_summary = export_summary.get("delivery") if isinstance(export_summary, dict) else None
        delivered = export_summary.get("records") if isinstance(export_summary, dict) else None
        if delivered is None and isinstance(delivery_summary, dict):
            delivered = delivery_summary.get("records_delivered")
        attempt_row = connection.execute(
            "SELECT COALESCE(SUM(CASE WHEN json_valid(payload_json) THEN "
            "COALESCE(CAST(json_extract(payload_json,'$.attempts') AS INTEGER), 1) ELSE 1 END), 0) "
            "FROM stage_checkpoints WHERE run_id=? AND stage='fetch' AND idempotency_key LIKE 'step:%'",
            (identity,),
        ).fetchone()
        attempts = int(attempt_row[0]) if attempt_row is not None else 0
        denominators = {
            "entities": int(connection.execute("SELECT COUNT(*) FROM records WHERE run_id=?", (identity,)).fetchone()[0]),
            "attempts": attempts,
            "delivered": delivered if type(delivered) is int and delivered >= 0 else None,
        }
        return {"state": "observed", "run_id": identity, "status": row["status"],
                "started_at": row["started_at"], "finished_at": row["finished_at"], "duration_seconds": duration,
                "denominators": denominators,
                "config_match": config_match,
                "setup_evidence": setup_evidence,
                "identity_confidence": ("legacy_config_path" if config.section("project").get("identity_origin") == "legacy_config_path"
                                        else "stable" if task_id and has_identity else "legacy_path"),
                **({"execution_plan": execution} if execution else {}),
                "stages": list(grouped.values()),
                "steps": steps, "steps_truncated": len(step_rows) > 500,
                "note": "步骤起止为实际执行证据；并发步骤耗时不能相加作为总耗时。缺少起止证据的阶段耗时为未知。"}
    except sqlite3.Error:
        return {"state": "unavailable", "stages": [], "reason": "运行数据库暂不可读，请稍后重试"}
    finally:
        connection.close()
