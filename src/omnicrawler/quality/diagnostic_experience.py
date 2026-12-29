"""Consistent, actionable diagnostics for desktop, CLI and SDK consumers."""

from __future__ import annotations

import json
import zipfile
from dataclasses import asdict, dataclass
from pathlib import Path

from ..security.paths import require_workspace_path
from .diagnostics import diagnose as _diagnose
from .diagnostics import redact_diagnostic_text, redact_diagnostic_value


@dataclass(frozen=True, slots=True)
class UserFacingDiagnostic:
    category: str
    what_happened: str
    possible_causes: tuple[str, ...]
    attempts: tuple[str, ...]
    actions: tuple[str, ...]
    data_impact: str
    recoverable: bool
    help_id: str


def diagnose(message: str, attempts: tuple[str, ...] = ()) -> UserFacingDiagnostic:
    """Compatibility DTO backed by the shared diagnostics engine."""
    report = _diagnose(message)
    legacy_category = {
        "rate_limited": "rate_limit",
        "access_policy": "login",
        "local_resource": "disk",
        "environment": "component",
        "template_or_extraction": "page_change",
    }.get(report.category.value, report.category.value)
    if report.network and report.network["http_exchange"] == "not_sent_for_this_check":
        # A rejected address is not a login problem.
        legacy_category = report.category.value
    return UserFacingDiagnostic(
        legacy_category,
        report.cause,
        (report.cause if report.network else message,),
        attempts,
        (report.action, "查看失败样本") if report.network else (report.action, "查看失败样本", "从最近检查点安全继续"),
        report.data_impact,
        report.retryable,
        report.help_id,
    )


_FAILURE_NEXT_STEP = {
    "fetch": "检查网络、访问范围与预算；在恢复页选择性重试失败请求，不要扩大抓取范围。",
    "extract": "查看该运行失败样本与字段规则；先用小样本试跑，再重跑正式任务。",
    "download": "核对附件链接、许可范围与文件哈希；只重试所选的失败附件。",
    "export": "检查交付目录是否可写、磁盘空间和导出配置；导出失败无需重新抓取网页。",
    "pdf": "检查 PDF/OCR 设置与扫描页证据；不要用空文本当作完整成果。",
}


def minimal_fault_note(config: object, *, run_id: str = "") -> dict:
    """Build a minimal locally-redacted fault note for one selected run.

    The note contains only the selected run identity, observed stage statuses and
    an actionable next step.  It never includes URLs, query values, page text,
    credentials, private paths or raw error strings. Unknown evidence is stated
    explicitly instead of being guessed. Nothing is uploaded anywhere.
    """
    from ..services.workflow_diagnostics import describe

    try:
        report = describe(config, run_id=run_id)  # type: ignore[arg-type]
    except (ValueError, OSError):
        # A missing/unknown selected run is evidence of absence, not a guess.
        report = {"runtime": {"state": "not_started", "stages": []}}
    runtime = report.get("runtime") or {}
    state = str(runtime.get("state") or "unknown")
    observed = state == "observed" and isinstance(runtime.get("run_id"), str)
    selected = str(runtime.get("run_id")) if observed else None
    stages = [item for item in (runtime.get("stages") or [])
              if isinstance(item, dict) and item.get("stage") != "plan_node"]
    failed = next((item for item in stages
                   if str(item.get("status")) in {"failed", "partial_success", "blocked", "cancelled"}), None)
    stage = str(failed.get("stage")) if failed is not None else None
    category = (stage + "_failed") if stage else "unknown"
    unknown = []
    if not observed:
        unknown.append("runtime_not_observed")
    if observed and failed is None:
        unknown.append("no_failed_stage_observed")
    if failed is not None and not (failed.get("error_types") or {}):
        unknown.append("error_type_unknown")
    visible = [{"stage": str(item.get("stage")), "status": str(item.get("status")), "observations": item.get("observations", 0)}
               for item in stages]
    note = {
        "format": "omnicrawler-fault-note-v1",
        "requested_run_id": run_id or None,
        "selected_run_id": selected,
        "run_status": str(runtime.get("status")) if observed else "unknown",
        "config_match": str(runtime.get("config_match") or "unknown"),
        "failure_stage": stage,
        "category": category,
        "observed_stages": visible,
        "unknown": unknown,
        "next_step": _FAILURE_NEXT_STEP.get(stage or "", "运行或失败阶段尚无可核对记录；请先记录一次运行，不要猜测原因。"),
    }
    return redact_diagnostic_value(note)


def write_minimal_fault_note(config: object, target: Path, *, run_id: str = "") -> dict:
    """Write the same note preview returns to a local file (never uploads)."""
    note = minimal_fault_note(config, run_id=run_id)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(note, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    return note


def create_redacted_support_bundle(
    destination: Path,
    diagnostic: UserFacingDiagnostic,
    logs: tuple[str, ...],
    *,
    root: Path | None = None,
) -> Path:
    """Create a local support ZIP; secrets are removed before any file is written.

    B06-006：destination 为外部可控写入点，强制位于 root（默认 CWD）内。
    """
    destination = require_workspace_path(
        destination, root=root if root is not None else Path.cwd(), what="支持包输出路径"
    )
    destination.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(redact_diagnostic_value(asdict(diagnostic)), ensure_ascii=False, indent=2)
    redacted_logs = "\n".join(redact_diagnostic_text(line) for line in logs)
    with zipfile.ZipFile(destination, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("diagnostic.json", payload)
        archive.writestr("logs-redacted.txt", redacted_logs)
        archive.writestr("PRIVACY.txt", "凭据、Cookie、Token 和 API Key 已在本机脱敏；请在发送前复核。\n")
    return destination
