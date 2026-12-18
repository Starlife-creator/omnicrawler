"""任务运行/恢复命令。"""

from __future__ import annotations

import sys
import time
from typing import Any

from ..core.config import load_config
from ..core.models import HTML_FALLBACK_TEXT_LIMIT
from ..services.application_service import ApplicationService


def execute(
    config: str, command: str, *,
    max_pages: int | None = None,
    retry_failed: bool = False,
    retry_batch_from: str | None = None,
    require_sample_match: bool = False,
    progress: bool = False,
    strict: bool = False,
) -> dict[str, Any]:
    """运行或恢复采集任务。

    支持 --progress 标志启用实时进度输出到 stderr。
    完成后自动打印结构化摘要。

    S2.4.1：strict 模式下仅 succeeded 且有效记录 > 0 的退出码为 0，
    否则退出码为 1；默认（非 strict）保持向前兼容，成功即 0。
    """
    if retry_batch_from is not None and (command != "run" or retry_failed or max_pages is not None):
        raise ValueError("--retry-batch-from 仅用于 run，不能同时续跑、重放死信或覆盖页数")
    if progress:
        _last = [0, time.monotonic()]

        def _on_progress(event: str, details: dict[str, Any]) -> None:
            if event == "crawl_progress":
                current = details.get("processed", 0)
                # E7：管线进度事件发的是 "limit" 键（_run.py），兼容 "total"
                total = details.get("limit") or details.get("total") or max_pages or 0
                url = (details.get("url") or "")[:70]  # E8：去掉恒真的 "url" or "" 死代码
                bar_width = 30
                if total:
                    filled = int(bar_width * current / total) if total else 0
                    bar = "█" * filled + "░" * (bar_width - filled)
                    pct = current * 100 // total if total else 0
                else:
                    bar = "?" * bar_width
                    pct = 0
                elapsed = time.monotonic() - _last[1]
                if current != _last[0]:
                    rate = (current - _last[0]) / max(elapsed, 0.1)
                    eta = (total - current) / max(rate, 0.01) if total else 0
                    eta_str = f"{eta:.0f}s" if eta < 120 else f"{eta/60:.1f}min"
                else:
                    eta_str = "---"
                _last[0] = current
                _last[1] = time.monotonic()
                print(
                    f"\r  [{bar}] {current}/{total} ({pct}%)  ETA {eta_str}  {url}",
                    end="", file=sys.stderr, flush=True,
                )

        callback = _on_progress
    else:
        callback = None

    loaded = load_config(config)
    # B02-026：CLI run 路径接入占位符门禁（fail-closed），与 GUI/worker 运行前检查对齐。
    # 整棵配置树扫描，覆盖 source.params / http.headers / pagination / max_pages 等全部字符串值。
    # 嵌入式/测试调用方若返回非标准配置对象（无 .raw），跳过检查不阻塞。
    raw_config = getattr(loaded, "raw", None)
    if isinstance(raw_config, dict):
        hits = _unresolved_placeholders(raw_config)
        if hits:
            print("❌ 配置中存在未替换的模板占位符，请先填充后再运行：", file=sys.stderr)
            for hit in hits:
                print(f"   - {hit}", file=sys.stderr)
            return {
                "status": "failed",
                "exit_code": 1,
                "failure_reason": "config_invalid",
                "records": 0,
                "errors": len(hits),
                "processed": 0,
                "elapsed_seconds": 0,
                "export": {},
                "workspace": str(getattr(loaded, "workspace", "")),
            }
    # E9：统一走 ApplicationService（内部透传 max_pages/callback 到 Pipeline.run），
    # 不再出现 max_pages 分支走 Pipeline、无 max_pages 分支走 ApplicationService 的双路径不一致。
    result = ApplicationService(loaded.path).run(
        resume=command == "resume",
        retry_failed=retry_failed,
        max_pages=max_pages,
        callback=callback,
        retry_batch_from=retry_batch_from,
        require_sample_match=require_sample_match,
    )

    if progress:
        print(file=sys.stderr)  # newline after progress bar

    status = result.get("status", "unknown")
    result["effective_records"] = int(result.get("records", 0))
    if status in {"failed", "cancelled"}:
        result["exit_code"] = 1
    elif strict:
        result["exit_code"] = (
            0 if status == "succeeded" and result["effective_records"] > 0 else 1
        )
    else:
        result["exit_code"] = 0

    # ★★ 2026-12-03（实测）：`load_config()` 会把校验告警存进 `config.warnings`，
    #   但 `run` 路径**从不读它**。实测：把 `crawl` 拼成 `cralw`，
    #
    #       validate  -> 告警：配置包含未知顶层段 'cralw'，是否想写 'crawl'？
    #       run       -> rc=0，**一字不提**，并且 max_pages 静默回到默认 100
    #
    #   用户以为设了 50 页，实际跑了 100 页。而他**没有任何线索**。
    #
    #   告警不进用户眼前 = 告警不存在。这里把它并入结果与 stderr（同
    #   `validate` / `plan` / `doctor` 一样的可见度）。
    _warnings = list(getattr(loaded, "warnings", ()) or ())
    if _warnings:
        result["warnings"] = _warnings
        for _warning in _warnings:
            print(f"⚠ {_warning}", file=sys.stderr)

    if result["exit_code"]:
        frontier = result.get("frontier")
        if status == "cancelled":
            result["failure_reason"] = "cancelled"
        elif (not result.get("failure_reason") and isinstance(frontier, dict)
              and frontier.get("blocked") and not result.get("processed")):
            result["failure_reason"] = "policy_blocked"

    _print_summary(result)
    if result["effective_records"] == 0 and result.get("failure_reason") != "browser_navigation_incomplete":
        print(_zero_record_hint(result))
    return result


def _zero_record_hint(result: dict[str, Any]) -> str:
    """按**运行状态**给出 0 记录的原因分支（走查 R2.1）。

    旧实现是一段静态文案，把三条「可能原因」一股脑列出来。实测（0.13.0，2026-09-18 走查）：
    同一工作区复跑时真因是「内容未变化，被增量去重跳过」—— 三条里一条都不沾边，
    用户被引向错误方向（去查 403、去换模板），而真正的下一步是 `export` 重导。

    这里改为**先给可判定的判断，再给该分支下的下一步命令**；判断依据全部取自本次运行
    已有的事实（frontier 状态、本次响应记录、已处理页数、错误数），不新增度量。
    """
    frontier = result.get("frontier")
    frontier = frontier if isinstance(frontier, dict) else {}
    blocked = int(frontier.get("blocked", 0) or 0)
    processed = int(result.get("processed", 0) or 0)
    records = int(result.get("records", 0) or 0)
    errors = int(result.get("errors", 0) or 0)
    # The count is run-scoped response rows, not a network request count or proof
    # that response bytes were archived or that the origin returned HTTP 200.
    run_id = result.get("run_id")
    count = result.get("responses")
    responses = count if isinstance(run_id, str) and run_id and type(count) is int and count >= 0 else None

    head = "\n⚠ 本次任务有效记录为 0。"
    if not processed and responses is not None and responses > 0:
        body = (
            f"\n   判断：本次已登记 {responses} 条响应记录，但没有完成页面处理。"
            "\n   下一步：查看这次运行的阶段明细，确认在哪一步停止。"
        )
    elif blocked and not processed:
        response_note = "本次没有登记响应记录。" if responses == 0 else ""
        body = (
            f"\n   判断：队列中有 {blocked} 个地址被安全策略或 robots 拦住。{response_note}"
            "\n   下一步：omnicrawler security-report 查看拦截明细；"
            "omnicrawler doctor 检查出网与配置。"
        )
    elif processed and not records:
        body = (
            f"\n   判断：已成功处理 {processed} 个页面，但一条记录都没产出。"
            "\n     · 若是**第二次及以后**的运行：内容未变化时会被增量去重跳过，"
            "本次 0 条**不代表失败**。若只想重导之前的结果，请从目标那一轮运行回执中取 run_id，"
            "先保留旧文件，再用 omnicrawler export --config <配置> --run-id <目标运行 ID>。"
            "省略 ID 可能累计整个工作区的历史记录。"
            "\n     · 若是**首次**运行：多为选择器与页面结构不匹配 —— "
            "omnicrawler field-suggest 推荐字段，或 omnicrawler sample 小样本试跑。"
            "\n   仍未解决：omnicrawler doctor 检查环境与出网。"
        )
    elif not processed:
        response_note = ("本次没有登记响应记录；仅凭此不能判断请求是否发出。"
                         if responses == 0 else "当前摘要不足以确认响应情况。")
        body = (
            f"\n   判断：本次没有完成页面处理。{response_note}"
            "\n   下一步：omnicrawler doctor 检查环境；"
            "omnicrawler preflight 做一次运行前检查。"
        )
    else:
        body = (
            "\n   判断：页面已抓取但未命中模板，且同时存在其他阻断因素。"
            "\n   下一步：omnicrawler doctor 检查环境；omnicrawler sample 小样本试跑验证模板。"
        )
    tail = ""
    if errors:
        tail = f"\n   另：本次记录到 {errors} 条错误，明细见工作区下的 error_center.html。"
    return head + body + tail


def _unresolved_placeholders(raw: dict[str, Any]) -> list[str]:
    """B02-026：扫描整棵配置树，返回含未替换占位符的字符串值（含键路径）。

    占位符形态复用 ``template_catalog.PLACEHOLDER_RE``（``{{identifier}}``），
    与模板声明同源，避免 ``{{ 任意文本 }}`` 注释性用法被误报。
    """
    from ..templates.template_catalog import PLACEHOLDER_RE

    hits: list[str] = []

    def _walk(node: Any, path: str) -> None:
        if isinstance(node, str):
            if PLACEHOLDER_RE.search(node):
                snippet = node[:80] + ("…" if len(node) > 80 else "")
                hits.append(f"{path}: {snippet}")
        elif isinstance(node, dict):
            for key, value in node.items():
                _walk(value, f"{path}.{key}" if path else str(key))
        elif isinstance(node, (list, tuple)):
            for index, value in enumerate(node):
                _walk(value, f"{path}[{index}]")

    _walk(raw, "")
    return hits



def print_submission_budget_cutoff(result: dict[str, Any]) -> None:
    """Expose one verified run receipt to people, without forwarding arbitrary warnings."""
    run_id, export, frontier = result.get("run_id"), result.get("export"), result.get("frontier")
    if (not isinstance(run_id, str) or not run_id or not isinstance(export, dict)
            or export.get("run_id") != run_id or not isinstance(frontier, dict)
            or result.get("status") not in ("succeeded", "partial_success", "failed")):
        return
    delivery = export.get("delivery")
    if not isinstance(delivery, dict) or delivery.get("budget_exhausted") is not True:
        return
    pending, actual_pending = delivery.get("frontier_pending"), frontier.get("pending")
    budget = delivery.get("submission_budget")
    if (type(pending) is not int or not 0 < pending <= 2**63 - 1 or type(actual_pending) is not int
            or actual_pending != pending or not isinstance(budget, dict) or budget.get("truncated") is not True):
        return
    from ..pipeline.submission_budget import submission_receipt
    receipt = submission_receipt(budget, result.get("processed"), pending)
    if receipt is None or not receipt["truncated"] or receipt["submitted"] > 2**63 - 1:
        return
    print(
        f"⚠ 采集被主请求提交预算截断：已提交 {receipt['submitted']} 次（非实际外发数），仍有 {pending} 个 URL 待抓。"
        "本次结果不完整，请核对 crawl.max_requests 及失败或拦截记录。",
        file=sys.stderr,
    )


def _print_summary(result: dict[str, Any]) -> None:
    """打印人类可读的任务完成摘要。"""
    status = result.get("status", "unknown")
    status_icon = {"succeeded": "✅", "cancelled": "⏹", "failed": "❌"}.get(status, "⚠")
    processed = result.get("processed", 0)
    records = result.get("records", 0)
    artifacts = result.get("artifacts", 0)
    elapsed = result.get("elapsed_seconds", 0)

    lines = [f"\n{status_icon} 任务 {status}"]
    if result.get("failure_reason") == "browser_navigation_incomplete":
        lines.append("   浏览器未在导航时限内完成 load；页面仍待处理，本次未发布。")
    if processed:
        lines.append(f"   采集页面: {processed}")
    if records:
        lines.append(f"   提取记录: {records}")
    cuts = result.get("html_fallback_text_truncations")
    if type(cuts) is int and 0 < cuts <= 2**63 - 1:
        lines.append(f"   ⚠ 基础正文截断 {cuts} 次：每条只保留前 {HTML_FALLBACK_TEXT_LIMIT} 个字符。"
                     "需要更长正文时，请在 extract.fields 中指定正文选择器。")
    if artifacts:
        lines.append(f"   下载附件: {artifacts}")
    if elapsed:
        lines.append(f"   耗时: {elapsed:.1f}s")
    errors = result.get("errors", 0)
    if errors:
        lines.append(f"   ⚠ 错误: {errors}")

    export = result.get("export", {})
    if isinstance(export, dict):
        from ..core.export_policy import failed_exporter_names
        for name in failed_exporter_names(export):
            lines.append(f"   ⚠ 导出器 {name} 交付失败；其他项见导出明细")
        for fmt, path in export.items():
            if isinstance(path, str) and path:
                lines.append(f"   📄 {fmt}: {path}")

    batch = result.get("batch_delivery")
    if isinstance(batch, dict) and batch.get("status") == "not_published" and batch.get("message"):
        lines.append(f"   {batch['message']}")

    page = result.get("page_markdown")
    if isinstance(page, dict):
        if page.get("status") == "succeeded":
            lines.append(f"   正文 Markdown: {page.get('output', '')}")
        else:
            lines.append(f"   正文 Markdown 未完成（不影响已交付记录）: {page.get('error', '请查看运行回执')}")
        if page.get("receipt_saved") is False:
            lines.append("   正文交付回执未确认入库，请核对产物后再重试。")

    workspace = result.get("workspace", "")
    if workspace:
        lines.append(f"\n   输出目录: {workspace}/output/")
        if records:
            lines.append("   重导本次: omnicrawler export -c <配置> --run-id <本次运行 ID>")

    print("\n".join(lines))
