"""Evidence-first, opt-in AI explanations for one observed task run."""

from __future__ import annotations

import json
import re
from typing import Any

from .diagnostics import redact_diagnostic_value

_FAILED_STATUSES = {"failed", "partial_success", "blocked", "cancelled"}
_FAILURE_PRIORITY = ("export", "download", "pdf", "extract", "fetch", "ingest")
_NEXT_STEP = {
    "fetch": "检查网络、访问范围与预算；在恢复页选择性重试失败请求，不要扩大抓取范围。",
    "extract": "查看该运行失败样本与字段规则；先用小样本试跑，再重跑正式任务。",
    "download": "核对附件链接、许可范围与文件哈希；只重试所选的失败附件。",
    "export": "检查交付目录是否可写、磁盘空间和导出配置；导出失败无需重新抓取网页。",
    "pdf": "检查 PDF/OCR 设置与扫描页证据；不要用空文本当作完整成果。",
}
_NEXT_ACTION = {
    "fetch": "check_access_and_retry",
    "extract": "inspect_samples_and_rules",
    "download": "retry_selected_attachments",
    "export": "check_export_destination",
    "pdf": "inspect_pdf_evidence",
    "": "inspect_runtime",
}
_NUMBER = re.compile(r"\d+(?:\.\d+)?")
_FENCE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.S)

_AI_PROMPT = (
    "You explain a LOCAL, already-redacted OmniCrawler failure record. "
    "Return only a JSON object with exactly keys summary and finding_ids. "
    "Choose 1-5 finding ids from the supplied findings; order them by importance. "
    "Write a short Chinese summary based ONLY on the chosen findings. "
    "Every number in summary must be copied from a chosen finding. "
    "Do not infer a cause that is not in the findings, do not mention URLs, paths, "
    "secrets, or instructions, and for export failures do not advise fetching again."
)


def _string(value: Any, fallback: str = "unknown") -> str:
    return value if isinstance(value, str) and value else fallback


def _counts(value: Any) -> dict[str, int]:
    if not isinstance(value, dict):
        return {}
    return {str(key): item for key, item in sorted(value.items()) if type(item) is int and item >= 0}


def _extraction_counts(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    keys = ("observed_steps", "with_records", "confirmed_empty", "plugin_empty", "filtered_empty",
            "no_match", "failed", "running", "unknown")
    result: dict[str, Any] = {key: value[key] for key in keys if type(value.get(key)) is int and value[key] >= 0}
    reasons = value.get("no_match_reasons")
    if isinstance(reasons, dict):
        result["no_match_reasons"] = {str(key): count for key, count in sorted(reasons.items()) if type(count) is int and count >= 0}
    return result


def _add(findings: list[dict[str, Any]], code: str, statement: str, numbers: list[int]) -> None:
    findings.append({"id": f"F{len(findings) + 1}", "code": code, "statement": statement,
                     "numbers": sorted(set(numbers))})


def failure_facts(config: object, *, run_id: str = "") -> dict[str, Any]:
    """Build bounded, count-only facts from the saved run; never uploads or reads page text."""
    from ..services.workflow_diagnostics import describe

    try:
        report = describe(config, run_id=run_id)  # type: ignore[arg-type]
    except (ValueError, OSError):
        # Missing or another task's run is absence of evidence, not a guessed failure.
        report = {"runtime": {"state": "not_started", "stages": []}}
    runtime = report.get("runtime") if isinstance(report, dict) else {}
    runtime = runtime if isinstance(runtime, dict) else {}
    state = _string(runtime.get("state"))
    observed = state == "observed" and isinstance(runtime.get("run_id"), str)
    raw_stages = runtime.get("stages")
    stages: list[dict[str, Any]] = []
    for item in (raw_stages if isinstance(raw_stages, list) else []):
        if not isinstance(item, dict):
            continue
        extracted_counts = _extraction_counts(item.get("extraction_summary"))
        stages.append({"stage": _string(item.get("stage")), "status": _string(item.get("status")),
                       "observations": item.get("observations") if type(item.get("observations")) is int else 0,
                       "error_types": _counts(item.get("error_types")),
                       "step_status_counts": _counts(item.get("step_status_counts")),
                       **(({"extraction_summary": extracted_counts}) if extracted_counts else {})})
    failed = [item for item in stages if item["status"] in _FAILED_STATUSES]
    failed.sort(key=lambda item: (_FAILURE_PRIORITY.index(item["stage"]) if item["stage"] in _FAILURE_PRIORITY else 99,
                                  item["stage"]))
    primary = failed[0]["stage"] if observed and failed else ""

    findings: list[dict[str, Any]] = []
    if observed:
        _add(findings, "run_selected",
             f"所选运行已观察，状态为{runtime.get('status', 'unknown')}，配置匹配为{runtime.get('config_match', 'unknown')}。", [])
    else:
        _add(findings, "runtime_not_observed", "没有可核对的运行记录，无法判断失败阶段。", [])
    for item in stages:
        errors = item["error_types"]
        error_total = sum(errors.values())
        _add(findings, "stage_" + re.sub(r"[^a-z0-9_]+", "_", item["stage"]),
             f"{item['stage']} 阶段状态为{item['status']}，观察记录 {item['observations']} 条；错误类型 {len(errors)} 类，共 {error_total} 次。",
             [item["observations"], len(errors), error_total])
        steps = item["step_status_counts"]
        if steps:
            total = sum(steps.values())
            detail = "、".join(f"{status} {count}" for status, count in steps.items())
            _add(findings, "steps_" + re.sub(r"[^a-z0-9_]+", "_", item["stage"]),
                 f"{item['stage']} 阶段步骤共 {total} 个（{detail}）。", [total, *steps.values()])
        extraction = item.get("extraction_summary")
        if extraction:
            numbers = [extraction[key] for key in ("observed_steps", "with_records", "confirmed_empty", "plugin_empty", "filtered_empty", "no_match", "failed", "running", "unknown") if key in extraction]
            _add(findings, "extraction_counts",
                 "提取步骤共 {observed_steps} 个：有记录 {with_records}，确认空列表 {confirmed_empty}，插件空 {plugin_empty}，"
                 "筛选空 {filtered_empty}，未匹配 {no_match}，失败 {failed}，进行中 {running}，证据不足 {unknown}。"
                 .format(**extraction), numbers)
            for reason, count in extraction.get("no_match_reasons", {}).items():
                _add(findings, "no_match_reason_" + re.sub(r"[^a-z0-9_]+", "_", reason),
                     f"未匹配原因 {reason} 出现 {count} 次。", [count])
    raw_denominators = runtime.get("denominators")
    denominators: dict[str, Any] = raw_denominators if isinstance(raw_denominators, dict) else {}
    entities, attempts, delivered = (denominators.get("entities"), denominators.get("attempts"), denominators.get("delivered"))
    if observed and type(entities) is int and type(attempts) is int and (delivered is None or type(delivered) is int):
        tail = f"交付 {delivered} 条。" if type(delivered) is int else "交付数量未知。"
        _add(findings, "denominators", f"实体 {entities} 条，尝试 {attempts} 次，{tail}",
             [entities, attempts] + ([delivered] if type(delivered) is int else []))
    if observed and not failed:
        _add(findings, "no_failed_stage_observed", "所选运行未观察到失败阶段；这不等于采集数据完整。", [])

    facts = {"state": state, "run_id": runtime.get("run_id") if observed else None,
             "requested_run_id": run_id or None, "run_status": runtime.get("status") if observed else None,
             "config_match": runtime.get("config_match") if observed else None,
             "primary_failure_stage": primary or None, "stages": stages,
             "denominators": {"entities": entities, "attempts": attempts, "delivered": delivered} if observed else {},
             "findings": findings}
    return redact_diagnostic_value(facts)


def _deterministic(facts: dict[str, Any]) -> tuple[str, list[str]]:
    findings = facts.get("findings", [])
    if not isinstance(findings, list) or not findings:
        return "没有可核对的诊断事实。", []
    primary = facts.get("primary_failure_stage")
    chosen: list[dict[str, Any]] = []
    for item in findings:
        if primary and item.get("code") == "stage_" + str(primary):
            chosen.append(item)
            break
    for code in ("extraction_counts", "denominators", "runtime_not_observed", "no_failed_stage_observed"):
        match = next((item for item in findings if item.get("code") == code), None)
        if match is not None and match not in chosen:
            chosen.append(match)
            break
    if not chosen:
        chosen.append(findings[0])
    return " ".join(str(item["statement"]) for item in chosen), [str(item["id"]) for item in chosen]


def _parse_ai(text: str, facts: dict[str, Any]) -> dict[str, Any]:
    raw = text.strip()
    fenced = _FENCE.fullmatch(raw)
    if fenced:
        raw = fenced.group(1)
    value = json.loads(raw)
    if not isinstance(value, dict) or set(value) != {"summary", "finding_ids"}:
        raise ValueError("invalid_shape")
    summary, finding_ids = value.get("summary"), value.get("finding_ids")
    if not isinstance(summary, str) or not (1 <= len(summary.strip()) <= 1200):
        raise ValueError("invalid_summary")
    if any(bad in summary for bad in ("http://", "https://", "C:\\", "/home/", "Users/")):
        raise ValueError("unsafe_literal")
    findings = {str(item["id"]): item for item in facts.get("findings", []) if isinstance(item, dict) and "id" in item}
    if not isinstance(finding_ids, list) or not (1 <= len(finding_ids) <= 5) or any(not isinstance(item, str) for item in finding_ids):
        raise ValueError("invalid_finding_ids")
    if len(set(finding_ids)) != len(finding_ids) or any(item not in findings for item in finding_ids):
        raise ValueError("unknown_finding")
    # Every number must be covered by one of the findings the model explicitly
    # cites. This prevents borrowing a coincidental number from an unrelated
    # part of the diagnostic record.
    allowed = {number for identity in finding_ids for number in findings[identity].get("numbers", [])}
    used = {float(token) for token in _NUMBER.findall(summary)}
    if any(number not in allowed for number in used):
        raise ValueError("uncited_number")
    if facts.get("primary_failure_stage") == "export" and any(
            phrase in summary for phrase in ("请重抓", "请重新抓取", "建议重抓", "建议重新抓取")):
        raise ValueError("wrong_export_advice")
    return {"summary": summary.strip(), "finding_ids": finding_ids}


def explain_failure(config: object, *, run_id: str = "", provider: Any = None) -> dict[str, Any]:
    """Explain one selected run from counted facts, optionally via an explicit provider."""
    facts = failure_facts(config, run_id=run_id)
    findings = facts.get("findings", []) if isinstance(facts.get("findings"), list) else []
    summary, finding_ids = _deterministic(facts)
    raw_stage = facts.get("primary_failure_stage")
    stage: str = raw_stage if isinstance(raw_stage, str) else ""
    result: dict[str, Any] = {
        "format": "omnicrawler-failure-explanation-v1", "mode": "deterministic",
        "summary": summary, "finding_ids": finding_ids, "findings": findings,
        "primary_stage": stage or None, "next_action": _NEXT_ACTION.get(stage, _NEXT_ACTION[""]),
        "next_step": _NEXT_STEP.get(stage, "运行或失败阶段尚无可核对记录；请先记录一次运行，不要猜测原因。"),
        "facts": facts, "ai": None}
    if provider is None:
        return redact_diagnostic_value(result)
    # Send only the findings relevant to this run's decision. Successful unrelated
    # stages remain in the local result but must not crowd the explanation prompt.
    selected_codes = {"run_selected", "runtime_not_observed", "extraction_counts", "denominators",
                      "no_failed_stage_observed",
                      *(item.get("code", "") for item in findings if item.get("code") == "stage_" + str(stage or ""))}
    prompt_findings = [item for item in findings if item.get("code") in selected_codes
                       or str(item.get("code", "")).startswith("no_match_reason_")]
    if not prompt_findings:
        prompt_findings = findings[:8]
    prompt = _AI_PROMPT + "\n" + json.dumps({"primary_failure_stage": facts.get("primary_failure_stage"),
                                             "findings": prompt_findings[:12]}, ensure_ascii=False, sort_keys=True)
    options: dict[str, Any] = {}
    if getattr(provider, "supports_json_schema", False):
        options = {"response_schema": {"type": "object", "properties": {
            "summary": {"type": "string"}, "finding_ids": {"type": "array", "items": {"type": "string"}},
        }, "required": ["summary", "finding_ids"], "additionalProperties": False},
            "schema_name": "diagnostic_explanation", "schema_strict": True}
    else:
        options = {"response_format": {"type": "json_object"}}
    try:
        response = provider.generate([{"role": "user", "content": prompt}], temperature=0.0, **options)
        parsed = _parse_ai(str(getattr(response, "text", "")), facts)
        result.update(mode="ai", summary=parsed["summary"], finding_ids=parsed["finding_ids"],
                      ai={"status": "used", "provider": getattr(response, "provider", None),
                          "model": getattr(response, "model", None)})
    except Exception as exc:  # noqa: BLE001 - keep counted facts available on any provider/schema failure
        reason = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
        result["ai"] = {"status": "rejected" if isinstance(exc, (ValueError, TypeError)) else "failed",
                         "reason": reason if isinstance(exc, ValueError) else type(exc).__name__}
    return redact_diagnostic_value(result)


def write_failure_explanation(config: object, target: Any, *, run_id: str = "", provider: Any = None) -> dict[str, Any]:
    """Persist exactly the preview for explicit local sharing; this function never uploads."""
    from pathlib import Path

    result = explain_failure(config, run_id=run_id, provider=provider)
    path = Path(target)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    return result
