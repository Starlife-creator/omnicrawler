"""运行状态查询命令。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..core.config import load_config
from ..core.run_state import TERMINAL_RUN_STATES
from ..state import StateStore
from ..state.state_store_discovery import run_end_coverage

_READBACK_LABELS = {
    "jsonl": "JSONL", "csv": "CSV", "xlsx": "XLSX", "parquet": "Parquet",
    "artifact_report": "附件核验报告（仅报告）",
}


def execute(config: str, *, output_format: str = "json") -> dict[str, Any]:
    loaded = load_config(config)
    database = loaded.workspace / "state.sqlite3"
    result: dict[str, Any]
    if not database.exists():
        result = {"crawl": {"status": "not_started", "database": str(database)}}
    else:
        with StateStore(database) as state:
            latest = state.latest_run()
            result = {"crawl": {"latest_run": latest, "totals": state.stats()}}
            # ★ 2026-11-28：失败的运行要给出**可操作的诊断**，而不只是状态字符串。
            #
            #   此前「为什么失败」只能靠用户自己翻日志 —— 而
            #   `quality.diagnostics.diagnose_from_state()` 明明写好了分类规则
            #   （网络瞬断 / 限流 / 选择器失效 / 登录失效 / 浏览器不可用…），
            #   却**零调用方**，而且内部调了一个不存在的方法（见该函数注释），
            #   修好后这里才有意义。
            #
            #   只在**确实有失败**时才做：成功运行的诊断结果是空列表，
            #   平白多一次查库不值得。
            run_id = str((latest or {}).get("run_id") or "").strip()
            if run_id:
                summary = _saved_summary((latest or {}).get("summary_json"))
                if (latest or {}).get("finished_at"):
                    result["crawl"]["coverage_at_run_end"] = run_end_coverage(summary, run_id)
                failed_run = bool(latest and latest.get("finished_at") and latest.get("status") == "failed")
                delivery = _delivery_status(state, run_id, summary, failed_run=failed_run)
                if delivery:
                    result["crawl"]["delivery"] = delivery
            totals = result["crawl"].get("totals") or {}
            # ★ 判据用**真实存在的键**：`stats()` 给的是
            #   `frontier{status:count}` / `responses` / `records` / `errors` / …
            #   —— 没有 `failed` 这个平铺键。我第一版按 `totals["failed"]` 判断，
            #   条件恒为假（`.get` 返回 None），诊断段永远不会出现。
            #
            #   失败有两种来源，都要算：
            #   · `errors` 表有记录（`add_error` 写入的异常明细）；
            #   · `frontier` 里有 `failed` 状态（请求级失败）。
            frontier = totals.get("frontier") or {}
            failed_count = int(frontier.get("failed") or 0)
            error_count = int(totals.get("errors") or 0)
            if run_id and (failed_count > 0 or error_count > 0):
                from ..quality.diagnostics import diagnose_from_state

                reports = diagnose_from_state(run_id, state)
                if reports:
                    result["diagnostics"] = [
                        {
                            "category": item.category.value,
                            "cause": item.cause,
                            "action": item.action,
                            "data_impact": item.data_impact,
                            "retryable": item.retryable,
                            "help_id": item.help_id,
                            **({"network": item.network} if item.network else {}),
                        }
                        for item in reports
                    ]
    # E3：配置路径由 execute 显式携带，避免 _print_text 永远打印空路径
    result["config_path"] = str(Path(config).expanduser().resolve())
    # ★★ 2026-12-03（实测）：`status` 把 `config_path` 报出来了，
    #   却**不报这个配置自己有什么问题**。实测把 `crawl` 拼成 `cralw`：
    #
    #       run     -> 告警了（上一轮修的）
    #       status  -> **一字不提**，只报 crawl 段里那些默认值
    #
    #   而 `status` 正是用户「不明白为什么跑成这样」时会去看的命令。
    #   同一份配置，四个命令提了、一个命令不提 —— 只要和其他命令对齐即可。
    _warnings = list(getattr(loaded, "warnings", ()) or ())
    if _warnings:
        result["warnings"] = _warnings
    pdf_settings = loaded.section("processors").get("pdf", {})
    configured = str(pdf_settings.get("project_config", "")).strip()
    pdf_project = (
        loaded.resolve(configured)
        if configured
        else loaded.workspace / "pdf" / "project.yaml"
    )
    if pdf_project.is_file():
        # 迁移后（2026-11-17）：PDF 工作台已迁成插件 document-workbench，
        # 宿主侧不再有 pdfx。状态查询改为经 facade 转给插件。
        #
        # 注意这里**不能抛异常**：`status` 是诊断命令，用户正是用它来查
        # "为什么没跑起来"。插件没装时给出 `plugin_not_installed` 比抛栈有用得多。
        from ..services import document_facade

        if not document_facade.document_capability()["available"]:
            result["pdf"] = {
                "status": "plugin_not_installed",
                "project_config": str(pdf_project),
                "hint": "文档工作台插件未安装（OmniCrawler 市场 → document-workbench）",
            }
        else:
            outcome = document_facade.run_operation(
                "pdf.status", {"config_path": str(pdf_project)}
            )
            if outcome.get("ok"):
                result["pdf"] = {
                    "project_config": str(pdf_project),
                    **dict(outcome.get("status") or {}),
                }
            else:
                result["pdf"] = {
                    "status": "unavailable",
                    "project_config": str(pdf_project),
                    "error": dict(outcome.get("error") or {}),
                }
    else:
        result["pdf"] = {"status": "not_configured"}

    if output_format == "text":
        _print_text(result)
    return result


def _print_text(result: dict[str, Any]) -> None:
    """以人类可读格式输出状态到 stdout。"""
    crawl = result.get("crawl", {})
    latest = crawl.get("latest_run") or {}
    totals = crawl.get("totals", {})

    print("═══ 采集状态 ═══")
    status = latest.get("status") or crawl.get("status") or "unknown"
    icons = {"succeeded": "✅", "running": "🔄", "failed": "❌", "cancelled": "⏹", "not_started": "⏳"}
    print(f"  状态:      {icons.get(status, '·')} {status}")
    if latest.get("run_id"):
        print(f"  运行 ID:   {latest['run_id']}")
    if latest.get("started_at"):
        print(f"  开始时间:  {latest['started_at']}")
    if latest.get("finished_at"):
        print(f"  结束时间:  {latest['finished_at']}")
    if latest.get("project_name"):
        print(f"  项目名称:  {latest['project_name']}")

    if coverage := crawl.get("coverage_at_run_end"):
        traversal = {"partial": "已观察路径仅部分完成", "observed_paths_exhausted": "已走完已观察到的路径"}
        print(f"  运行结束时: {traversal.get(coverage['observed_traversal'], '已观察路径证据不足')}；全站覆盖未知。")
        counts = [f"{label} {coverage[key]}" for key, label in (
            ("known_discovery_gaps", "已知遗漏链接"), ("workspace_unfinished_requests", "当时工作区未完成请求"),
            ("historical_gap_paths", "历史未解决路径"), ("failed_discovery_steps", "失败的发现步骤"),
            ("unrecorded_discovery_steps", "无清单的发现步骤"),
        ) if key in coverage and (coverage[key] or key in ("known_discovery_gaps", "workspace_unfinished_requests"))]
        if counts:
            print("              " + "，".join(counts))
        if coverage["observed_traversal"] == "partial" and (notes := _collection_end_notes(latest)):
            print("  结束细节：" + "；".join(notes))
    delivery = crawl.get("delivery")
    if delivery:
        _print_delivery(delivery)
    if totals:
        _print_workspace_totals(totals)

    diagnostics = result.get("diagnostics") or []
    if diagnostics:
        print("\n═══ 最近运行的诊断 ═══")
        for category, cause in dict.fromkeys((d["category"], d["cause"]) for d in diagnostics):
            print(f"  {category}: {cause}")
        print("  用 --json 查看处理建议和数据影响。")
    for warning in result.get("warnings", ()):
        print(f"  ⚠ {warning}")

    pdf = result.get("pdf", {})
    if pdf:
        print()
        print("═══ PDF 子项目 ═══")
        pdf_status = pdf.get("status", "unknown")
        print(f"  状态:      {pdf_status}")
        if pdf.get("project_config"):
            print(f"  配置:      {pdf['project_config']}")
        if pdf.get("hint"):
            print(f"  提示:      {pdf['hint']}")
        if pdf.get("error"):
            print("  使用 --json 查看文档工作台的错误详情。")

    db_path = crawl.get("database", "")
    if db_path:
        print(f"\n💾 数据库: {db_path}")
    # E3：配置路径由 execute 携带（不再是永不写入的 _config_path）。
    # ★ 2026-12-02 修：旧实现**无条件**打印这一行；而调用方（以及
    #   上面 `config_path` 不存在的分支）可能压根没有这个键，于是用户看到一行尾巴
    #   空白的「配置:」——那不是信息，是一个看起来像缺数据的伪装。有才打印。
    config_path = str(result.get("config_path") or "")
    if config_path:
        print(f"   配置:    {config_path}")


def _saved_summary(summary_json: object) -> dict[str, Any]:
    if not isinstance(summary_json, str):
        return {}
    try:
        summary = json.loads(summary_json)
    except (ValueError, RecursionError):
        return {}  # Legacy/damaged detail must not hide the rest of status.
    return summary if isinstance(summary, dict) else {}


def _collection_end_notes(latest: dict[str, Any]) -> list[str]:
    """Summarize only this finished run's saved collection facts, not today's queue."""
    run_id, status, finished = (latest.get(key) for key in ("run_id", "status", "finished_at"))
    if (not isinstance(run_id, str) or not run_id
            or not all(isinstance(value, str) and value for value in (status, finished))):
        return []
    if status not in TERMINAL_RUN_STATES:
        return []
    summary = _saved_summary(latest.get("summary_json"))
    if (summary.get("run_id") != run_id or summary.get("status") != status
            or run_end_coverage(summary, run_id)["observed_traversal"] != "partial"):
        return []

    notes: list[str] = []
    export = summary.get("export")
    delivery = export.get("delivery") if isinstance(export, dict) and export.get("run_id") == run_id else None
    frontier = summary.get("frontier")
    if (status != "cancelled" and isinstance(delivery, dict) and delivery.get("budget_exhausted") is True
            and isinstance(frontier, dict)):
        pending, processed = delivery.get("frontier_pending"), summary.get("processed")
        saved = delivery.get("submission_budget")
        maximum = saved.get("maximum") if isinstance(saved, dict) else None
        pages = delivery.get("effective_max_pages")
        if (type(pending) is int and type(frontier.get("pending")) is int
                and 0 < pending < 2**63 and pending == frontier["pending"]
                and type(processed) is int and 0 <= processed < 2**63):
            from ..pipeline.submission_budget import submission_receipt

            if (isinstance(saved, dict) and saved.get("truncated") is True
                    and type(maximum) is int and 1 <= maximum < 2**63
                    and (proof := submission_receipt(saved, processed, pending)) and proof["truncated"]):
                notes.append("主请求提交额度已截断本轮采集")
            if (status in ("succeeded", "partial_success") and delivery.get("page_budget_exhausted") is True
                    and type(pages) is int and 0 <= pages == processed):
                notes.append("页数上限已截断本轮采集")
    errors = summary.get("errors")
    if type(errors) is int and 0 < errors < 2**63:
        notes.append(f"本轮记录 {errors} 条错误")
    return notes


def _delivery_status(state: StateStore, run_id: str, summary: dict[str, Any], *,
                     failed_run: bool) -> dict[str, Any] | None:
    """Keep the immutable run-end outcome separate from the mutable delivery ledger."""
    export = summary.get("export")
    if not isinstance(export, dict):
        return None
    outcome = export.get("delivery_outcome")
    if not isinstance(outcome, dict) or not isinstance(outcome.get("exporters"), dict):
        return None
    primary = outcome.get("primary")
    facts: dict[str, dict[str, Any]] = {}
    for name, attempt in outcome["exporters"].items():
        if not isinstance(attempt, dict) or not isinstance(attempt.get("required"), bool):
            continue
        at_end = attempt.get("status")
        if at_end not in ("succeeded", "failed", "not_attempted"):
            continue
        facts[name] = {
            "required": attempt["required"], "at_run_end": at_end,
            "latest_receipt": state.export_receipt_status(f"{run_id}:export:{name}"),
        }
        # A repair can change the latest receipt, never why this run ended.
        # Project only the host's failed primary shape, not plugin/retry data.
        surface = attempt.get("readback")
        if (failed_run and name == primary == "default" and attempt["required"] and at_end == "failed"
                and summary.get("run_id") == run_id and summary.get("status") == "failed"
                and set(export) == {"delivery_outcome"} and set(outcome) == {"primary", "status", "exporters"}
                and outcome["status"] == "failed" and attempt.get("reason") == "invalid_input"
                and set(attempt) == {"status", "reason", "required", "readback"}
                and isinstance(surface, str) and surface in _READBACK_LABELS):
            facts[name]["readback_at_run_end"] = surface
    if not isinstance(primary, str) or primary not in facts:
        return None
    return {"primary": primary, "exporters": facts}


def _print_delivery(delivery: dict[str, Any]) -> None:
    labels = {"succeeded": "成功", "failed": "失败", "not_attempted": "未执行",
              "running": "进行中", "retrying": "等待重试", None: "无回执"}
    primary = delivery["primary"]
    exporters = delivery["exporters"]
    print("\n═══ 最近运行的导出交付 ═══")
    for name, fact in exporters.items():
        role = "主交付" if name == primary else ("必需" if fact["required"] else "可选")
        receipt = labels.get(fact["latest_receipt"], "未知")
        print(f"  {name}（{role}）: 运行结束时 {labels[fact['at_run_end']]}；最新回执 {receipt}")
        if surface := fact.get("readback_at_run_end"):
            print(f"    运行结束时：{_READBACK_LABELS[surface]} 读回复核失败")
    primary_ok = exporters[primary]["latest_receipt"] == "succeeded"
    if primary_ok and any(name != primary and fact["latest_receipt"] == "failed"
                          for name, fact in exporters.items()):
        print("  核对配置后可单独补导：omnicrawler export -c <配置> --run-id <运行ID> --retry-exporter <导出器ID>")


def _print_workspace_totals(totals: dict[str, Any]) -> None:
    # StateStore.stats() groups the persisted workspace queue by status, not by run.
    frontier = totals.get("frontier", {})
    total = sum(frontier.values())
    processed = sum(frontier.get(key, 0) for key in ("done", "failed", "blocked"))
    print("\n═══ 工作区统计 ═══")
    if total:
        bar_width = 20
        filled = bar_width * processed // total
        bar = "█" * filled + "░" * (bar_width - filled)
        print(f"  已处理（含失败和拦截）: [{bar}] {processed}/{total} ({processed * 100 // total}%)")
    for key, label in (("done", "已完成"), ("in_progress", "进行中"), ("pending", "待处理"),
                       ("failed", "失败"), ("blocked", "已拦截")):
        print(f"  {label}:    {frontier.get(key, 0)}")
    if totals.get("records"):
        print(f"  提取记录:  {totals['records']}")
    if totals.get("artifacts"):
        print(f"  附件:      {totals['artifacts']}")
